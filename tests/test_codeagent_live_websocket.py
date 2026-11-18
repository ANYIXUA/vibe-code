import asyncio
from dataclasses import replace
from types import SimpleNamespace

from app.api.routes import code_agent as routes
from app.core.runtime import bind_runtime
from app.services.codeagent_response_preview import ResponsePreviewReporter
from test_codeagent_response_preview import MemoryRedis
from test_codeagent_websocket import _FakeSessionFactory, _RecordingWebSocket, _event, _settings


def test_authenticated_previews_do_not_change_event_cursor_or_repeat_revisions(monkeypatch, make_test_runtime):
    redis = MemoryRedis()
    reporter = ResponsePreviewReporter(redis, task_id="task-1", execution_claim_id="claim-1",
        tenant_id="tenant-a", owner_username="alice", turn=1, is_live=lambda: True,
        emit_metadata=lambda *args: None)
    reporter({"event": "model_request_started", "request_id": "stream-1", "model": "fixture", "attempt": 1})
    reporter({"event": "model_content_delta", "request_id": "stream-1", "delta": "live text", "first_token_ms": 3})
    factory = _FakeSessionFactory([[_event(1, "model_request_started")], [], [], [_event(2, "completed")]],
        statuses=["running", "running", "running", "completed"])
    cursors, delays = [], []

    def owned(db, task_id, username, *, tenant_id):
        assert username == "alice" and tenant_id == "tenant-a"
        return SimpleNamespace(id=task_id, status=db.task_status, execution_claim_id="claim-1", cancel_requested_at=None)

    def events(db, task_id, username, **kwargs):
        cursors.append(kwargs["after_sequence"])
        return list(db.events)

    async def wait(ws, delay):
        delays.append(delay)
        return True

    monkeypatch.setattr(routes, "get_owned_task", owned)
    monkeypatch.setattr(routes, "list_codeagent_task_events", events)
    websocket = _RecordingWebSocket()
    with bind_runtime(replace(make_test_runtime(_settings()), redis_client=redis)):
        asyncio.run(routes.stream_task_events_over_websocket(websocket, "task-1", "alice", "tenant-a", 0,
            factory, wait_for_activity=wait))

    previews = [item for item in websocket.messages if item["type"] == "response_preview"]
    assert len(previews) == 1
    assert previews[0]["preview"]["text"] == "live text"
    assert "sequence" not in previews[0]
    assert cursors == [0, 1, 1, 1, 2]
    assert websocket.messages[-1]["last_sequence"] == 2
    assert all(delay <= 0.1 for delay in delays)
    assert factory.closed_count == factory.created_count


def test_cancel_intent_suppresses_temporary_body(monkeypatch, make_test_runtime):
    redis = MemoryRedis()
    reporter = ResponsePreviewReporter(redis, task_id="task-1", execution_claim_id="claim-1",
        tenant_id="tenant-a", owner_username="alice", turn=1, is_live=lambda: True,
        emit_metadata=lambda *args: None)
    reporter({"event": "model_request_started", "request_id": "stream-1", "model": "fixture", "attempt": 1})
    reporter({"event": "model_content_delta", "request_id": "stream-1", "delta": "do not deliver"})
    factory = _FakeSessionFactory([[]])
    monkeypatch.setattr(routes, "get_owned_task", lambda *args, **kwargs: SimpleNamespace(
        id="task-1", status="running", execution_claim_id="claim-1", cancel_requested_at=object()))
    monkeypatch.setattr(routes, "list_codeagent_task_events", lambda *args, **kwargs: [])
    websocket = _RecordingWebSocket()

    async def stop(*args):
        return False

    with bind_runtime(replace(make_test_runtime(_settings()), redis_client=redis)):
        asyncio.run(routes.stream_task_events_over_websocket(websocket, "task-1", "alice", "tenant-a", 0,
            factory, wait_for_activity=stop))
    assert not websocket.messages
