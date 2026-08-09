from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from fastapi import HTTPException

from app.api.routes.code_agent import list_codeagent_task_events_for_task
from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask, CodeAgentTaskEvent
from app.services.persistence import (
    create_codeagent_task_event,
    list_codeagent_task_events,
    update_codeagent_task_failed,
)


def _make_test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _make_task(db, requested_by: str = "alice") -> CodeAgentTask:
    session = ChatSession(owner_username=requested_by, title="事件测试")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(session_id=session.id, requested_by=requested_by, topic="接口报错排查")
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def test_worker_appends_events_after_existing_attempt() -> None:
    from app.workers.codeagent_worker import _event_sink_start_sequence

    db = _make_test_db()
    task = _make_task(db)
    create_codeagent_task_event(
        db,
        task,
        {"sequence": 1, "event": "workflow_started", "stage": "workflow", "message": "started"},
    )
    create_codeagent_task_event(
        db,
        task,
        {"sequence": 23, "event": "failed", "stage": "agent_runtime", "message": "failed"},
    )

    assert _event_sink_start_sequence(db, task) == 24


def test_worker_starts_first_event_at_sequence_one() -> None:
    from app.workers.codeagent_worker import _event_sink_start_sequence

    db = _make_test_db()
    task = _make_task(db)

    assert _event_sink_start_sequence(db, task) == 1


def test_create_task_event_is_idempotent_by_task_and_sequence() -> None:
    db = _make_test_db()
    task = _make_task(db)
    payload = {
        "sequence": 1,
        "event": "workflow_started",
        "stage": "workflow",
        "message": "CodeAgent workflow started.",
    }

    first = create_codeagent_task_event(db, task, payload)
    second = create_codeagent_task_event(db, task, payload)

    events = db.query(CodeAgentTaskEvent).all()
    assert first.id == second.id
    assert len(events) == 1
    assert first.task_id == task.id
    assert first.session_id == task.session_id
    assert first.requested_by == "alice"
    assert first.sequence == 1
    assert first.payload["event"] == "workflow_started"


def test_list_task_events_filters_owner_and_after_sequence() -> None:
    db = _make_test_db()
    task = _make_task(db, requested_by="alice")
    create_codeagent_task_event(
        db,
        task,
        {"sequence": 1, "event": "workflow_started", "stage": "workflow", "message": "started"},
    )
    create_codeagent_task_event(
        db,
        task,
        {"sequence": 2, "event": "context_retrieved", "stage": "retrieval", "message": "retrieved"},
    )
    db.add(
        CodeAgentTaskEvent(
            task_id=task.id,
            session_id=task.session_id,
            requested_by="bob",
            sequence=3,
            event="completed",
            stage="workflow",
            message="other owner",
            payload={"sequence": 3, "event": "completed"},
        )
    )
    db.commit()

    events = list_codeagent_task_events(
        db,
        task.id,
        "alice",
        tenant_id="default",
        after_sequence=1,
        limit=10,
    )

    assert [event.sequence for event in events] == [2]
    assert events[0].event == "context_retrieved"


def test_task_events_endpoint_returns_owned_events() -> None:
    db = _make_test_db()
    task = _make_task(db, requested_by="alice")
    create_codeagent_task_event(
        db,
        task,
        {"sequence": 1, "event": "workflow_started", "stage": "workflow", "message": "started"},
    )

    response = list_codeagent_task_events_for_task(
        task.id,
        current_user={
            "username": "alice",
            "role": "user",
            "tenant_id": "default",
            "permission_tags": ["public"],
        },
        db=db,
    )

    assert response["task_id"] == task.id
    assert response["events"][0]["sequence"] == 1
    assert response["events"][0]["payload"]["event"] == "workflow_started"


def test_task_events_endpoint_hides_other_users_task() -> None:
    db = _make_test_db()
    task = _make_task(db, requested_by="alice")

    try:
        list_codeagent_task_events_for_task(
            task.id,
            current_user={
                "username": "bob",
                "role": "user",
                "tenant_id": "default",
                "permission_tags": ["public"],
            },
            db=db,
        )
    except HTTPException as exc:
        assert exc.status_code == 404
    else:
        raise AssertionError("Expected HTTPException for another user's task.")


def test_failed_task_records_error_without_final_report() -> None:
    db = _make_test_db()
    task = _make_task(db, requested_by="alice")

    updated = update_codeagent_task_failed(
        db,
        task,
        "retrieval gate blocked",
        required_claim_id=None,
    )

    assert updated.status == "failed"
    assert updated.last_error == "retrieval gate blocked"
    assert updated.final_report == ""


def test_worker_persists_streamed_workflow_events(monkeypatch) -> None:
    from app.services.codeagent_agent_runtime import AgentEvent
    from app.workers.codeagent_worker import _run_workflow_with_event_persistence

    captured = []
    task = SimpleNamespace(
        id="task-1",
        session_id="session-1",
        requested_by="alice",
        topic="接口报错排查",
        agent_name="debugger",
        retry_count=0,
        status="queued",
        is_deleted=False,
        updated_at=None,
    )

    class FakeRuntime:
        def run(self, request):
            yield AgentEvent(
                event="workflow_started",
                stage="workflow",
                message="started",
                payload={"agent": {"name": request.agent_name}},
            )
            yield AgentEvent(
                event="completed",
                stage="workflow",
                message="done",
                payload={
                    "stop_reason": "completed",
                    "result": {"plan": ["p"], "findings": ["f"], "final_report": "answer"},
                },
            )

    class FakeSink:
        def __init__(self, db, **kwargs):
            pass

        def persist(self, task, event):
            captured.append(event)

    monkeypatch.setattr("app.workers.codeagent_worker.DatabaseEventSink", FakeSink)
    monkeypatch.setattr("app.workers.codeagent_worker._event_sink_start_sequence", lambda db, task: 1)

    result = _run_workflow_with_event_persistence(
        object(),
        task,
        required_claim_id=None,
        runtime=FakeRuntime(),
    )

    assert result["final_report"] == "answer"
    assert [event.event for event in captured] == ["workflow_started", "completed"]
    assert captured[0].payload["agent"]["name"] == "debugger"
