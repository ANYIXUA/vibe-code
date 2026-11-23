"""Bounded temporary assistant previews; never an execution or verification fact."""
from __future__ import annotations

import json
import time
from typing import Callable, Mapping
from redis.exceptions import RedisError


MAX_PREVIEW_BYTES = 32_000
PREVIEW_TTL_SECONDS = 600
_STATES = frozenset({"generating", "received", "correcting", "interrupted", "verified"})


def _key(task_id: str, execution_claim_id: str) -> str:
    return f"codeagent:response-preview:{task_id}:{execution_claim_id}"


def _milliseconds(value):
    return value if type(value) is int and 0 <= value <= 86_400_000 else None


def read_response_preview(redis_client, *, task_id: str, execution_claim_id: str,
                          tenant_id: str, owner_username: str) -> dict | None:
    """Caller must authenticate task ownership first; validate the full stored scope too."""
    if not execution_claim_id:
        return None
    try:
        raw = redis_client.get(_key(task_id, execution_claim_id))
        if not isinstance(raw, (str, bytes)) or len(raw) > MAX_PREVIEW_BYTES + 4096:
            return None
        record = json.loads(raw)
        if not isinstance(record, dict) or any(record.get(key) != value for key, value in (
            ("task_id", task_id), ("execution_claim_id", execution_claim_id),
            ("tenant_id", tenant_id), ("owner_username", owner_username),
        )):
            return None
        preview = record.get("preview")
        if (not isinstance(preview, dict) or set(preview) != {
                "stream_id", "revision", "state", "text", "model", "turn", "first_token_ms",
                "elapsed_ms", "truncated", "streaming"}
                or not isinstance(preview["stream_id"], str) or not 1 <= len(preview["stream_id"]) <= 200
                or type(preview["revision"]) is not int or preview["revision"] < 1
                or preview["state"] not in _STATES
                or not isinstance(preview["text"], str) or len(preview["text"].encode()) > MAX_PREVIEW_BYTES
                or not isinstance(preview["model"], str) or len(preview["model"]) > 160
                or type(preview["turn"]) is not int or not 1 <= preview["turn"] <= 100
                or type(preview["truncated"]) is not bool or type(preview["streaming"]) is not bool
                or any(value is not None and _milliseconds(value) is None
                       for value in (preview["first_token_ms"], preview["elapsed_ms"]))):
            return None
        return preview
    except (AttributeError, OSError, ValueError, TypeError, RedisError):
        return None


class ResponsePreviewReporter:
    """Coalesce content snapshots, with separate body-free durable lifecycle metadata."""

    def __init__(self, redis_client, *, task_id: str, execution_claim_id: str, tenant_id: str,
                 owner_username: str, turn: int, emit_metadata: Callable[[str, dict], None],
                 is_live: Callable[[], bool], clock: Callable[[], float] = time.monotonic):
        self.redis_client = redis_client
        self.identity = dict(task_id=task_id, execution_claim_id=execution_claim_id,
                             tenant_id=tenant_id, owner_username=owner_username)
        self.turn = turn
        self.emit_metadata = emit_metadata
        self.is_live = is_live
        self.clock = clock
        self.preview: dict | None = None
        self.last_published_at = float("-inf")

    @property
    def stream_id(self) -> str | None:
        return self.preview["stream_id"] if self.preview else None

    def _publish(self) -> None:
        if self.preview is None:
            return
        self.preview["revision"] += 1
        self.last_published_at = self.clock()
        record = json.dumps({**self.identity, "preview": self.preview}, ensure_ascii=False)
        try:
            self.redis_client.setex(_key(self.identity["task_id"], self.identity["execution_claim_id"]),
                                    PREVIEW_TTL_SECONDS, record)
        except (AttributeError, OSError, ValueError, TypeError, RedisError):
            # Preview availability must not alter model decisions or execution facts.
            pass

    def _metadata(self, event: str, **extra) -> None:
        self.emit_metadata(event, {
            "stream_id": self.preview["stream_id"], "model": self.preview["model"], "turn": self.turn,
            "first_token_ms": self.preview["first_token_ms"], "elapsed_ms": self.preview["elapsed_ms"],
            **extra,
        })

    def __call__(self, update: Mapping[str, object]) -> bool:
        if not self.is_live():
            return False
        event = update.get("event")
        request_id = str(update.get("request_id") or "")
        if event == "model_request_started":
            if not request_id or len(request_id) > 200:
                return True
            if self.preview is not None:
                self.discard("interrupted")
            self.preview = {
                "stream_id": request_id, "revision": 0, "state": "generating", "text": "",
                "model": str(update.get("model") or "")[:160], "turn": self.turn,
                "first_token_ms": None, "elapsed_ms": 0, "truncated": False, "streaming": True,
            }
            max_output_tokens = update.get("max_output_tokens")
            if type(max_output_tokens) is not int or max_output_tokens < 1:
                max_output_tokens = None
            self._metadata(event, attempt=update.get("attempt", 1),
                           timeout_ms=_milliseconds(update.get("timeout_ms")), max_output_tokens=max_output_tokens)
            self._publish()
        elif self.preview is not None and request_id == self.stream_id:
            for field in ("first_token_ms", "elapsed_ms"):
                value = _milliseconds(update.get(field))
                if value is not None:
                    self.preview[field] = value
            if type(update.get("streaming")) is bool:
                self.preview["streaming"] = update["streaming"]
            if event == "model_response_streaming":
                self._metadata(event)
            elif event == "model_content_delta":
                delta = update.get("delta")
                if not isinstance(delta, str) or not delta:
                    return True
                first = not self.preview["text"]
                encoded = (self.preview["text"] + delta).encode("utf-8")
                if len(encoded) > MAX_PREVIEW_BYTES:
                    self.preview["truncated"] = True
                self.preview["text"] = encoded[:MAX_PREVIEW_BYTES].decode("utf-8", errors="ignore")
                if first or self.clock() - self.last_published_at >= 0.1:
                    self._publish()
            elif event == "model_response_received":
                self.preview["model"] = str(update.get("model") or self.preview["model"])[:160]
                self.preview["state"] = "received"
                self._metadata(event, action=update.get("action"))
                self._publish()
                if update.get("action") != "finish":
                    self.discard("interrupted")
            elif event == "model_response_error":
                self.preview.update(text="", state="interrupted")
                self._metadata(event, error_code=update.get("code"))
                self._publish()
        return True

    def discard(self, state: str = "correcting") -> None:
        if self.preview is None or self.preview["state"] in {"correcting", "interrupted", "verified"}:
            return
        self.preview.update(text="", state=state if state in _STATES else "interrupted")
        self._metadata("model_response_discarded", state=self.preview["state"])
        self._publish()

    def accept(self) -> None:
        if self.preview is not None:
            self.preview.update(text="", state="verified")
            self._publish()
