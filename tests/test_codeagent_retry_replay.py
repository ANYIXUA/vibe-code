from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes.code_agent import stream_task_events_over_websocket
from app.core.config import Settings
from app.core.runtime import RuntimeResources, bind_runtime
from app.db.base import Base
from app.db.models import CodeAgentTaskEvent
from app.services.codeagent_agent_runtime import AgentEvent
from app.services.persistence import create_codeagent_task, create_session, get_task_by_id
from app.services.task_queue import CodeAgentQueueMessage
from app.workers import codeagent_worker as worker


class RecordingWebSocket:
    def __init__(self):
        self.frames = []
        self.closed = []

    async def send_json(self, frame):
        self.frames.append(frame)

    async def close(self, code):
        self.closed.append(code)


@pytest.fixture
def retry_runtime():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    settings = Settings(_env_file=None, app_env="test", database_url_override="sqlite://",
                        codeagent_retry_backoff_seconds=0, codeagent_max_retries=3)
    runtime = RuntimeResources(settings, engine, factory, object(), object(), None)
    with bind_runtime(runtime):
        with factory() as db:
            session = create_session(db, "alice", tenant_id="tenant-a")
            task = create_codeagent_task(db, session.id, "alice", "retry replay", tenant_id="tenant-a")
            task_id = task.id
        yield factory, task_id
    engine.dispose()


def seed_history(factory, task_id, *, final_status="completed", count=7):
    with factory() as db:
        task = get_task_by_id(db, task_id)
        # An old persisted failure must remain readable after the format changes.
        names = {2: "task_running", 3: "failed", 4: "task_queued", count - 1: "completed", count: "task_completed"}
        db.add_all([
            CodeAgentTaskEvent(task_id=task_id, session_id=task.session_id, requested_by="alice",
                               tenant_id="tenant-a", permission_tags=["public"], sequence=seq,
                               event=names.get(seq, "progress"), stage="runtime", message="history",
                               payload={"event": names.get(seq, "progress"), "sequence": seq})
            for seq in range(2, count + 1)
        ])
        task.status = final_status
        db.commit()


def stream(factory, task_id, *, after=0, wait=None):
    socket = RecordingWebSocket()

    async def disconnect_when_idle(_socket, _delay):
        return False

    asyncio.run(stream_task_events_over_websocket(socket, task_id, "alice", "tenant-a", after,
                                                 factory, wait_for_activity=wait or disconnect_when_idle))
    return socket


@pytest.mark.parametrize("after", [0, 3, 7])
def test_old_failed_history_replays_to_current_completed_status(retry_runtime, after):
    factory, task_id = retry_runtime
    seed_history(factory, task_id)
    socket = stream(factory, task_id, after=after)
    assert [frame["sequence"] for frame in socket.frames if frame["type"] == "task_event"] == list(range(after + 1, 8))
    assert socket.frames[-1] == {"type": "stream_end", "task_id": task_id, "last_sequence": 7, "task_status": "completed"}
    assert socket.closed == [1000]


def test_replay_drains_more_than_one_hundred_pages_and_post_terminal_facts(retry_runtime):
    factory, task_id = retry_runtime
    seed_history(factory, task_id, count=10003)
    socket = stream(factory, task_id)
    assert [frame["sequence"] for frame in socket.frames if frame["type"] == "task_event"] == list(range(1, 10004))
    assert socket.frames[-1]["last_sequence"] == 10003
    assert socket.frames[-1]["task_status"] == "completed"


def test_cancelled_task_ends_even_when_cursor_is_past_its_last_event(retry_runtime):
    factory, task_id = retry_runtime
    seed_history(factory, task_id, final_status="cancelled")
    socket = stream(factory, task_id, after=7)
    assert socket.frames == [{"type": "stream_end", "task_id": task_id, "last_sequence": 7, "task_status": "cancelled"}]


@pytest.mark.parametrize("after", [0, 7])
def test_waiting_approval_pauses_only_after_all_history_is_drained(retry_runtime, after):
    factory, task_id = retry_runtime
    seed_history(factory, task_id, final_status="waiting_confirmation")
    socket = stream(factory, task_id, after=after)
    assert [frame["sequence"] for frame in socket.frames if frame["type"] == "task_event"] == list(range(after + 1, 8))
    assert socket.frames[-1] == {"type": "stream_paused", "task_id": task_id,
                                 "last_sequence": 7, "task_status": "waiting_confirmation"}
    assert socket.closed == [1000]


def test_live_worker_retry_then_success_stays_open_and_replays(retry_runtime, monkeypatch):
    factory, task_id = retry_runtime

    class RetryThenSuccess:
        calls = 0

        def __init__(self, **_kwargs):
            pass

        def run(self, request):
            type(self).calls += 1
            if self.calls == 1:
                yield AgentEvent(event="failed", stage="runtime", message="temporary model failure",
                                 payload={"error": "temporary model failure", "stop_reason": "model_unavailable", "retryable": True})
            else:
                yield AgentEvent(event="completed", stage="runtime", message="recovered",
                                 payload={"result": {"status": "completed", "final_report": "recovered"}})

    monkeypatch.setattr(worker, "AgentRuntime", RetryThenSuccess)
    # Queue transport is external; retain the actual Worker and database transitions.
    monkeypatch.setattr(worker, "schedule_codeagent_task_retry", lambda *_args, **_kwargs: None)
    assert worker.process_queue_message(CodeAgentQueueMessage("first", task_id, "test"))
    with factory() as db:
        assert get_task_by_id(db, task_id).status == "queued"
        events = db.query(CodeAgentTaskEvent).filter_by(task_id=task_id).order_by(CodeAgentTaskEvent.sequence).all()
        assert [event.event for event in events] == ["task_created", "task_running", "attempt_failed", "task_queued"]
        assert events[2].payload["retryable"] is True

    polls = []

    async def finish_retry(_socket, _delay):
        polls.append(True)
        assert len(polls) == 1
        assert worker.process_queue_message(CodeAgentQueueMessage("second", task_id, "retry"))
        return True

    live = stream(factory, task_id, wait=finish_retry)
    assert len(polls) == 1
    assert live.frames[-1]["task_status"] == "completed"
    live_events = [frame["event"]["event"] for frame in live.frames if frame["type"] == "task_event"]
    assert live_events == ["task_created", "task_running", "attempt_failed", "task_queued", "task_running", "completed", "task_completed"]
    for after in [0, 3]:
        replay = stream(factory, task_id, after=after)
        assert [frame["event"]["event"] for frame in replay.frames if frame["type"] == "task_event"] == live_events[after:]
        assert replay.frames[-1]["task_status"] == "completed"
