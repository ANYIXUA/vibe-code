"""Transient previews are bounded, claim-scoped, and separate from execution facts."""
import importlib
import json
from contextlib import nullcontext

import pytest


class MemoryRedis:
    def __init__(self):
        self.values = {}
        self.writes = []
        self.expirations = {}

    def setex(self, key, ttl, value):
        self.values[key] = value
        self.writes.append((key, ttl, value))

    def get(self, key):
        return self.values.get(key)

    def pipeline(self, *, transaction):
        return nullcontext(self)

    def rpush(self, key, value):
        self.values.setdefault(key, []).append(value)

    def ltrim(self, key, start, end):
        self.values[key] = self.lrange(key, start, end)

    def lrange(self, key, start, end):
        return self.values.get(key, [])[start:None if end == -1 else end + 1]

    def expire(self, key, ttl):
        self.expirations[key] = ttl

    def execute(self):
        pass


IDENTITY = dict(task_id="task-1", tenant_id="tenant-a", owner_username="alice", execution_claim_id="claim-1")


def setup_reporter(*, redis=None, live=lambda: True):
    module = importlib.import_module("app.services.codeagent_response_preview")
    redis = redis if redis is not None else MemoryRedis()
    now, metadata = [0.0], []
    reporter = module.ResponsePreviewReporter(redis, **IDENTITY, turn=2, clock=lambda: now[0],
        is_live=live, emit_metadata=lambda event, payload: metadata.append((event, payload)))
    return module, redis, reporter, now, metadata


def start(reporter):
    return reporter({"event": "model_request_started", "request_id": "stream-1", "model": "fixture-model", "attempt": 1})


def delta(reporter, value, **extra):
    return reporter({"event": "model_content_delta", "request_id": "stream-1", "model": "fixture-model",
        "delta": value, "first_token_ms": 0, "elapsed_ms": 12, **extra})


def test_first_content_is_immediate_with_true_zero_ms_timing_and_no_durable_body():
    module, redis, reporter, _, metadata = setup_reporter()
    assert start(reporter) is True
    assert delta(reporter, "你好") is True
    preview = module.read_response_preview(redis, **IDENTITY)
    assert preview["text"] == "你好"
    assert preview["first_token_ms"] == 0
    assert preview["turn"] == 2
    assert preview["state"] == "generating"
    assert all("你好" not in json.dumps(payload, ensure_ascii=False) for _, payload in metadata)
    assert metadata[0][0] == "model_request_started"


def test_coalescing_preserves_all_content_and_flushes_at_response_end():
    module, redis, reporter, now, _ = setup_reporter()
    start(reporter)
    delta(reporter, "A")
    writes = len(redis.writes)
    delta(reporter, "B")
    assert len(redis.writes) == writes
    now[0] = 0.2
    delta(reporter, "C")
    delta(reporter, "D")
    reporter({"event": "model_response_received", "request_id": "stream-1", "model": "fixture-model",
        "action": "finish", "elapsed_ms": 25, "first_token_ms": 0})
    preview = module.read_response_preview(redis, **IDENTITY)
    assert preview["text"] == "ABCD"
    assert preview["state"] == "received"
    assert preview["revision"] > 1


@pytest.mark.parametrize("override", [
    {"tenant_id": "tenant-b"}, {"owner_username": "bob"},
    {"execution_claim_id": "claim-2"}, {"task_id": "task-2"},
])
def test_preview_never_crosses_task_owner_tenant_or_worker_claim(override):
    module, redis, reporter, _, _ = setup_reporter()
    start(reporter)
    delta(reporter, "private draft")
    assert module.read_response_preview(redis, **{**IDENTITY, **override}) is None


def test_draft_body_is_bounded_and_storage_expires():
    module, redis, reporter, _, _ = setup_reporter()
    start(reporter)
    delta(reporter, "附件内容" * 20_000)
    preview = module.read_response_preview(redis, **IDENTITY)
    assert len(preview["text"].encode("utf-8")) <= module.MAX_PREVIEW_BYTES
    assert preview["truncated"] is True
    assert all(0 < ttl <= 900 for _, ttl, _ in redis.writes)


@pytest.mark.parametrize("state", ["correcting", "interrupted"])
def test_discard_clears_body_and_emits_stream_identity_to_prevent_resurrection(state):
    module, redis, reporter, _, metadata = setup_reporter()
    start(reporter)
    delta(reporter, "rejected draft")
    reporter.discard(state)
    preview = module.read_response_preview(redis, **IDENTITY)
    assert preview["text"] == ""
    assert preview["state"] == state
    assert metadata[-1][0] == "model_response_discarded"
    assert metadata[-1][1]["stream_id"] == "stream-1"
    assert "rejected draft" not in json.dumps(metadata)


def test_accept_clears_temporary_body():
    module, redis, reporter, _, _ = setup_reporter()
    start(reporter)
    delta(reporter, "verified draft")
    reporter.accept()
    preview = module.read_response_preview(redis, **IDENTITY)
    assert preview["state"] == "verified"
    assert preview["text"] == ""


def test_finished_previews_are_bounded_and_scoped_to_the_task_claim():
    module, redis, _, _, _ = setup_reporter()
    for index in range(18):
        _, _, reporter, _, _ = setup_reporter(redis=redis)
        request_id = f"stream-{index}"
        reporter({"event": "model_request_started", "request_id": request_id, "model": "fixture-model"})
        reporter({"event": "model_response_received", "request_id": request_id, "action": "finish"})
        reporter.accept(f"{index}:" + "草稿\n" * 9000)

    previews = module.read_finished_response_previews(redis, **IDENTITY)
    assert [item["stream_id"] for item in previews] == [f"stream-{index}" for index in range(2, 18)]
    assert all(item["truncated"] and len(item["text"].encode()) <= module.MAX_PREVIEW_BYTES for item in previews)
    assert list(redis.expirations.values()) == [module.PREVIEW_TTL_SECONDS]
    assert module.read_finished_response_previews(redis, **{**IDENTITY, "owner_username": "bob"}) == ()
    assert module.read_finished_response_previews(redis, **{**IDENTITY, "execution_claim_id": "claim-2"}) == ()


def test_timeout_records_one_body_free_error_and_retires_the_preview():
    module, redis, reporter, _, metadata = setup_reporter()
    reporter({"event": "model_request_started", "request_id": "stream-1",
              "model": "fixture-model", "timeout_ms": 20_000, "max_output_tokens": 4096})
    delta(reporter, "draft")
    reporter({"event": "model_response_error", "request_id": "stream-1",
              "code": "model_deadline_exceeded", "elapsed_ms": 20_003})
    reporter.discard("interrupted")
    assert [event for event, _ in metadata] == ["model_request_started", "model_response_error"]
    assert metadata[0][1]["timeout_ms"] == 20_000
    assert metadata[0][1]["max_output_tokens"] == 4096
    assert metadata[1][1]["error_code"] == "model_deadline_exceeded"
    assert metadata[1][1]["elapsed_ms"] == 20_003
    assert "draft" not in json.dumps(metadata)
    assert module.read_response_preview(redis, **IDENTITY)["text"] == ""


def test_inactive_worker_requests_provider_interruption_without_publishing():
    _, redis, reporter, _, metadata = setup_reporter(live=lambda: False)
    assert start(reporter) is False
    assert not redis.writes
    assert not metadata


def test_unavailable_preview_store_does_not_break_model_execution():
    class BrokenRedis:
        def get(self, *args):
            raise OSError("offline")

        def setex(self, *args):
            raise OSError("offline")

    module, redis, reporter, _, metadata = setup_reporter(redis=BrokenRedis())
    assert start(reporter) is True
    assert delta(reporter, "answer") is True
    assert module.read_response_preview(redis, **IDENTITY) is None
    assert metadata[0][0] == "model_request_started"


def test_malformed_or_oversized_snapshot_is_not_served():
    module, redis, reporter, _, _ = setup_reporter()
    start(reporter)
    key = redis.writes[-1][0]
    for invalid in ("not-json", "x" * 100_000, json.dumps({"preview": {"text": "injected"}})):
        redis.values[key] = invalid
        assert module.read_response_preview(redis, **IDENTITY) is None


def test_real_redis_connection_failure_is_optional_for_execution():
    from redis.exceptions import ConnectionError

    class OfflineRedis(MemoryRedis):
        def get(self, key):
            raise ConnectionError("offline")

        def setex(self, *args):
            raise ConnectionError("offline")

    module, redis, reporter, _, _ = setup_reporter(redis=OfflineRedis())
    assert start(reporter) is True
    assert delta(reporter, "visible") is True
    assert module.read_response_preview(redis, **IDENTITY) is None
