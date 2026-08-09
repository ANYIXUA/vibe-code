from __future__ import annotations

import logging
from dataclasses import replace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.retry import ExponentialBackoff
from app.core.runtime import bind_runtime
from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask
from app.services.persistence import TaskStateConflict, transition_codeagent_task
from app.services.task_queue import CodeAgentQueueMessage


def _make_test_db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _make_task(
    db: Session,
    *,
    status: str = "queued",
    state_version: int = 0,
) -> CodeAgentTask:
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="state transition test",
        tenant_id="tenant-a",
        permission_tags=["public"],
        status=status,
        state_version=state_version,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _no_jitter_policy() -> ExponentialBackoff:
    return ExponentialBackoff(
        base_seconds=0.01,
        max_seconds=1.0,
        multiplier=2.0,
        jitter_ratio=0.0,
        random_float=lambda: 0.0,
    )


def test_task_state_version_defaults_to_zero() -> None:
    db = _make_test_db()
    task = _make_task(db)

    assert task.state_version == 0


def test_state_transition_backoff_cap_must_cover_initial_delay() -> None:
    with pytest.raises(ValueError, match="state transition backoff"):
        Settings(
            _env_file=None,
            state_transition_backoff_initial_seconds=1.0,
            state_transition_backoff_max_seconds=0.5,
        )


def test_task_transition_retries_a_stale_compare_and_swap_version() -> None:
    db = _make_test_db()
    task = _make_task(db)
    delays: list[float] = []

    result = transition_codeagent_task(
        db,
        task.id,
        expected_version=-1,
        allowed_statuses={"queued"},
        next_status="running",
        updates={"next_retry_at": None},
        retry_policy=_no_jitter_policy(),
        max_attempts=2,
        sleep=delays.append,
    )

    assert result.status == "running"
    assert result.state_version == 1
    assert delays == [0.01]


def test_task_transition_increments_version_exactly_once() -> None:
    db = _make_test_db()
    task = _make_task(db)

    result = transition_codeagent_task(
        db,
        task.id,
        expected_version=task.state_version,
        allowed_statuses={"queued"},
        next_status="running",
        updates={},
        retry_policy=_no_jitter_policy(),
        max_attempts=3,
        sleep=pytest.fail,
    )

    assert result.status == "running"
    assert result.state_version == 1


def test_task_transition_is_idempotent_only_when_target_fields_match() -> None:
    db = _make_test_db()
    task = _make_task(db, status="completed", state_version=4)
    task.final_report = "persisted report"
    db.commit()

    repeated = transition_codeagent_task(
        db,
        task.id,
        expected_version=3,
        allowed_statuses={"running"},
        next_status="completed",
        updates={"final_report": "persisted report"},
        retry_policy=_no_jitter_policy(),
        max_attempts=3,
        sleep=pytest.fail,
    )

    assert repeated.status == "completed"
    assert repeated.state_version == 4

    with pytest.raises(TaskStateConflict):
        transition_codeagent_task(
            db,
            task.id,
            expected_version=3,
            allowed_statuses={"running"},
            next_status="completed",
            updates={"final_report": "different report"},
            retry_policy=_no_jitter_policy(),
            max_attempts=3,
            sleep=pytest.fail,
        )


def test_terminal_incompatible_task_transition_does_not_sleep_or_retry() -> None:
    db = _make_test_db()
    task = _make_task(db, status="failed", state_version=2)

    with pytest.raises(TaskStateConflict) as exc_info:
        transition_codeagent_task(
            db,
            task.id,
            expected_version=1,
            allowed_statuses={"queued"},
            next_status="running",
            updates={},
            retry_policy=_no_jitter_policy(),
            max_attempts=3,
            sleep=pytest.fail,
        )

    assert exc_info.value.attempts == 1


def test_exhausted_task_transition_logs_safe_attempt_without_sleep(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = _make_test_db()
    task = _make_task(db)

    with caplog.at_level(logging.WARNING), pytest.raises(TaskStateConflict) as exc_info:
        transition_codeagent_task(
            db,
            task.id,
            expected_version=-1,
            allowed_statuses={"queued"},
            next_status="running",
            updates={},
            retry_policy=_no_jitter_policy(),
            max_attempts=1,
            sleep=pytest.fail,
        )

    assert exc_info.value.attempts == 1
    record = next(
        item
        for item in caplog.records
        if getattr(item, "event", "") == "task_state_transition_exhausted"
    )
    assert record.task_id == task.id
    assert record.attempt == 1
    assert record.retry_delay_ms == 0


@pytest.mark.parametrize(
    ("current_status", "should_acknowledge"),
    [("completed", True), ("queued", False)],
)
def test_worker_does_not_schedule_business_retry_for_state_conflicts(
    monkeypatch: pytest.MonkeyPatch,
    bound_test_runtime,
    current_status: str,
    should_acknowledge: bool,
) -> None:
    from app.workers import codeagent_worker

    db = _make_test_db()
    task = _make_task(db)
    factory = sessionmaker(bind=db.get_bind(), autoflush=False, autocommit=False)

    def conflict(*args, **kwargs):
        raise TaskStateConflict(
            task.id,
            attempts=3,
            current_status=current_status,
        )

    monkeypatch.setattr(codeagent_worker, "update_codeagent_task_running", conflict)
    monkeypatch.setattr(
        codeagent_worker,
        "_schedule_retry_or_dead_letter",
        lambda *args, **kwargs: pytest.fail(
            "state conflicts must not consume task retry budget"
        ),
    )
    runtime = replace(bound_test_runtime, session_factory=factory)

    with bind_runtime(runtime):
        result = codeagent_worker.process_queue_message(
            CodeAgentQueueMessage(message_id="state-race", task_id=task.id, source="test")
        )

    assert result is should_acknowledge
