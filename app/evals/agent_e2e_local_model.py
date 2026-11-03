"""OpenAI-compatible tool calls through a loopback-only HTTP model endpoint."""
from __future__ import annotations

import http.client
import json
import time
import uuid
from urllib.parse import urlsplit

from app.services.model_gateway import ModelAgentResponse, ModelGateway, ModelGatewayError


MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class LocalToolCallingModel:
    def __init__(self, base_url: str, model_id: str, timeout_seconds: float = 30.0) -> None:
        parsed = urlsplit(base_url)
        if (parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("model endpoint must be a credential-free HTTP loopback URL")
        try:
            port = parsed.port or 80
        except ValueError as exc:
            raise ValueError("invalid loopback model port") from exc
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("model_id is required")
        if not 0 < timeout_seconds <= 300:
            raise ValueError("timeout_seconds must be between 0 and 300")
        # Avoid DNS/hosts-file resolution when the caller specifies localhost.
        self.host = "127.0.0.1" if parsed.hostname == "localhost" else parsed.hostname
        self.port = port
        self.path = (parsed.path.rstrip("/") or "/v1") + "/chat/completions"
        self.model_id = model_id
        self.timeout_seconds = timeout_seconds

    def _request(self, payload: dict[str, object]) -> dict[str, object]:
        from app.services.model_governance import current_model_context, ModelAccounting
        context = current_model_context()
        if context.task_id is None:
            return self._transport(payload)
        # Evaluation has its own bound SQLite runtime: use the same durable
        # admission/accounting as production, never the user's production DB.
        from app.core.runtime import get_runtime
        runtime = get_runtime()
        payload = dict(payload, max_tokens=min(int(payload.get('max_tokens', runtime.settings.model_max_output_tokens)),
                                              runtime.settings.model_max_output_tokens))
        accounting = ModelAccounting(runtime.settings, runtime.session_factory)
        if context.deadline is not None and time.monotonic() >= context.deadline:
            raise ModelGatewayError('Local model deadline exceeded.', code='model_deadline_exceeded')
        call_id = accounting.reserve(payload=payload,
            body=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8'),
            interface='chat', invocation_id=str(uuid.uuid4()), provider_attempt=1)
        started = time.monotonic()
        raw, error, sent = None, None, False
        try:
            if context.deadline is not None and time.monotonic() >= context.deadline:
                raise ModelGatewayError('Local model deadline exceeded.', code='model_deadline_exceeded')
            sent = True
            raw = self._transport(payload)
            return raw
        except ModelGatewayError as exc:
            error = exc
            raise
        finally:
            accounting.settle(call_id, raw=raw, error=error, request_sent=sent,
                              latency_ms=int((time.monotonic() - started) * 1000))

    def _transport(self, payload: dict[str, object]) -> dict[str, object]:
        connection = None
        try:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            from app.services.model_governance import current_model_context
            deadline = current_model_context().deadline
            timeout = self.timeout_seconds if deadline is None else min(self.timeout_seconds, deadline - time.monotonic())
            if timeout <= 0:
                raise ModelGatewayError('Local model deadline exceeded.', code='model_deadline_exceeded')
            connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
            connection.request("POST", self.path, body=body,
                               headers={"Content-Type": "application/json", "Accept": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise ModelGatewayError(f"Local model returned HTTP {response.status}.")
            data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise ModelGatewayError("Local model response exceeded size limit.")
            decoded = json.loads(data.decode("utf-8"))
            if not isinstance(decoded, dict):
                raise ModelGatewayError("Local model response must be an object.")
            return decoded
        except (OSError, TimeoutError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            if isinstance(exc, ModelGatewayError):
                raise
            raise ModelGatewayError("Local model transport or JSON response failed.") from None
        finally:
            if connection is not None:
                connection.close()

    def chat_with_tools(self, *, messages: list[dict[str, object]],
                        tools: list[dict[str, object]], model: str | None = None) -> ModelAgentResponse:
        # AgentRuntime may forward its configured provider name; evaluation must
        # pin the explicitly selected local model for reproducible comparisons.
        selected = self.model_id
        payload: dict[str, object] = {
            "model": selected, "messages": messages, "temperature": 0.0,
        }
        if tools:
            payload["tools"] = [ModelGateway._openai_tool(tool) for tool in tools]
            payload["parallel_tool_calls"] = False
        raw = self._request(payload)
        choices = raw.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ModelGatewayError("Local model did not return a valid choice.")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ModelGatewayError("Local model did not return a valid assistant message.")
        decision = ModelGateway._parse_agent_decision(message)
        return ModelAgentResponse(decision=decision, model=str(raw.get("model") or selected), raw=raw)

    def chat_json(self, *, messages: list[dict[str, str]], model: str | None = None,
                  max_output_tokens: int | None = None) -> dict[str, object]:
        payload: dict[str, object] = {
            "model": self.model_id, "messages": messages, "temperature": 0.0,
            "response_format": {"type": "json_object"},
        }
        if max_output_tokens is not None:
            payload["max_tokens"] = max_output_tokens
        raw = self._request(payload)
        try:
            content = raw["choices"][0]["message"]["content"]
            result = json.loads(content)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise ModelGatewayError("Local model did not return valid JSON content.") from None
        if not isinstance(result, dict):
            raise ModelGatewayError("Local model JSON content must be an object.")
        return result
