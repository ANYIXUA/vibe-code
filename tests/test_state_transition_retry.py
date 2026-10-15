from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.retry import ExponentialBackoff
from app.core.runtime import bind_runtime
from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask
from app.services.persistence import (
    TaskStateConflict,
    transition_codeagent_task,
    update_codeagent_task_failed,
    update_codeagent_task_retry_scheduled,
)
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
        updates={"next_retry_at": None, "execution_claim_id": "claim-a"},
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
        updates={"execution_claim_id": "claim-a"},
        retry_policy=_no_jitter_policy(),
        max_attempts=3,
        sleep=pytest.fail,
    )

    assert result.status == "running"
    assert result.state_version == 1


@pytest.mark.parametrize(
    "updates",
    [
        {},
        {"execution_claim_id": ""},
        {"execution_claim_id": "   "},
        {"execution_claim_id": 42},
        {"execution_claim_id": "x" * 65},
    ],
)
def test_running_transition_requires_a_valid_execution_claim(
    updates: dict[str, object],
) -> None:
    db = _make_test_db()
    task = _make_task(db)

    with pytest.raises(ValueError, match="execution_claim_id"):
        transition_codeagent_task(
            db,
            task.id,
            expected_version=task.state_version,
            allowed_statuses={"queued"},
            next_status="running",
            updates=updates,
        )

    db.expire_all()
    persisted = db.query(CodeAgentTask).filter_by(id=task.id).one()
    assert persisted.status == "queued"
    assert persisted.state_version == 0


def test_only_the_matching_task_execution_claim_is_idempotent() -> None:
    db = _make_test_db()
    task = _make_task(db)

    claimed = transition_codeagent_task(
        db,
        task.id,
        expected_version=0,
        allowed_statuses={"queued", "running"},
        next_status="running",
        updates={"execution_claim_id": "claim-a"},
        retry_policy=_no_jitter_policy(),
        max_attempts=3,
        sleep=pytest.fail,
    )
    repeated = transition_codeagent_task(
        db,
        task.id,
        expected_version=0,
        allowed_statuses={"queued", "running"},
        next_status="running",
        updates={"execution_claim_id": "claim-a"},
        retry_policy=_no_jitter_policy(),
        max_attempts=3,
        sleep=pytest.fail,
    )

    assert claimed.execution_claim_id == "claim-a"
    assert repeated.execution_claim_id == "claim-a"
    assert repeated.state_version == 1

    with pytest.raises(TaskStateConflict) as exc_info:
        transition_codeagent_task(
            db,
            task.id,
            expected_version=0,
            allowed_statuses={"queued", "running"},
            next_status="running",
            updates={"execution_claim_id": "claim-b"},
            retry_policy=_no_jitter_policy(),
            max_attempts=3,
            sleep=pytest.fail,
        )

    assert exc_info.value.attempts == 1
    db.expire_all()
    assert db.query(CodeAgentTask).filter_by(id=task.id).one().execution_claim_id == "claim-a"


def test_replaced_task_claim_cannot_complete_the_new_owners_work() -> None:
    db = _make_test_db()
    task = _make_task(db)
    first_claim = transition_codeagent_task(
        db,
        task.id,
        expected_version=0,
        allowed_statuses={"queued", "running"},
        next_status="running",
        updates={"execution_claim_id": "claim-a"},
    )
    first_claim_version = first_claim.state_version
    second_claim = transition_codeagent_task(
        db,
        task.id,
        expected_version=first_claim_version,
        allowed_statuses={"running"},
        next_status="running",
        updates={"execution_claim_id": "claim-b"},
    )

    with pytest.raises(TaskStateConflict):
        transition_codeagent_task(
            db,
            task.id,
            expected_version=first_claim_version,
            expected_claim_id="claim-a",
            allowed_statuses={"running"},
            next_status="completed",
            updates={
                "final_report": "stale owner result",
                "execution_claim_id": "claim-a",
            },
            retry_policy=_no_jitter_policy(),
            max_attempts=3,
            sleep=pytest.fail,
        )

    db.expire_all()
    persisted = db.query(CodeAgentTask).filter_by(id=task.id).one()
    assert persisted.status == "running"
    assert persisted.execution_claim_id == "claim-b"
    assert persisted.state_version == second_claim.state_version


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
            updates={"execution_claim_id": "claim-a"},
            retry_policy=_no_jitter_policy(),
            max_attempts=3,
            sleep=pytest.fail,
        )

    assert exc_info.value.attempts == 1


def test_retry_schedule_recomputes_relative_count_after_a_cas_conflict(
    tmp_path,
    bound_test_runtime,
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'state-retry.sqlite3'}")
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    creator = factory()
    task = _make_task(creator)
    first = factory()
    second = factory()
    first_task = first.query(CodeAgentTask).filter_by(id=task.id).one()
    stale_task = second.query(CodeAgentTask).filter_by(id=task.id).one()

    update_codeagent_task_retry_scheduled(
        first,
        first_task,
        "first",
        1,
        required_claim_id=None,
    )
    with bind_runtime(bound_test_runtime):
        result = update_codeagent_task_retry_scheduled(
            second,
            stale_task,
            "second",
            2,
            required_claim_id=None,
        )

    assert result.retry_count == 2
    assert result.last_error == "second"
    assert result.state_version == 2


def test_stale_unclaimed_task_cannot_fail_a_new_execution_owner(
    tmp_path,
    bound_test_runtime,
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'state-owner.sqlite3'}")
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    creator = factory()
    task = _make_task(creator)
    stale_session = factory()
    owner_session = factory()
    stale_task = stale_session.query(CodeAgentTask).filter_by(id=task.id).one()
    owner_task = owner_session.query(CodeAgentTask).filter_by(id=task.id).one()
    transition_codeagent_task(
        owner_session,
        task.id,
        expected_version=owner_task.state_version,
        allowed_statuses={"queued", "running"},
        next_status="running",
        updates={"execution_claim_id": "claim-b"},
    )

    with bind_runtime(bound_test_runtime), pytest.raises(TaskStateConflict):
        update_codeagent_task_failed(
            stale_session,
            stale_task,
            "stale failure",
            required_claim_id=None,
        )

    owner_session.expire_all()
    persisted = owner_session.query(CodeAgentTask).filter_by(id=task.id).one()
    assert persisted.status == "running"
    assert persisted.execution_claim_id == "claim-b"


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
            updates={"execution_claim_id": "claim-a"},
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


def test_two_workers_claiming_one_task_execute_the_workflow_once(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    bound_test_runtime,
) -> None:
    from app.workers import codeagent_worker

    engine = create_engine(
        f"sqlite:///{tmp_path / 'worker-claim.sqlite3'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    setup = factory()
    task = _make_task(setup)
    workflow_started = threading.Event()
    release_workflow = threading.Event()
    workflow_calls: list[str] = []

    def run_workflow(db, claimed_task, **kwargs):
        workflow_calls.append(claimed_task.id)
        workflow_started.set()
        assert release_workflow.wait(timeout=5)
        return {"plan": [], "findings": [], "final_report": "done"}

    monkeypatch.setattr(
        codeagent_worker,
        "_run_workflow_with_event_persistence",
        run_workflow,
    )
    monkeypatch.setattr(codeagent_worker, "create_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(codeagent_worker, "_task_is_running_stale", lambda updated_at: False)
    runtime = replace(bound_test_runtime, session_factory=factory)
    message = CodeAgentQueueMessage(message_id="claim-race", task_id=task.id, source="test")

    def process() -> bool:
        with bind_runtime(runtime):
            return codeagent_worker.process_queue_message(message)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(process)
        assert workflow_started.wait(timeout=5)
        second = executor.submit(process)
        assert second.result(timeout=5) is False
        release_workflow.set()
        assert first.result(timeout=5) is True

    assert workflow_calls == [task.id]


@pytest.mark.parametrize(
    "outcome",
    [
        "success",
        "waiting_confirmation",
        "terminal_failure",
        "retry_failure",
        "dead_letter",
    ],
)
def test_replaced_worker_claim_cannot_mutate_the_new_owner_after_refresh(
    outcome: str,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    bound_test_runtime,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.workers import codeagent_worker

    engine = create_engine(
        f"sqlite:///{tmp_path / f'worker-takeover-{outcome}.sqlite3'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    setup = factory()
    task = _make_task(setup)
    workflow_started = threading.Event()
    release_workflow = threading.Event()
    dlq_calls: list[str] = []

    if outcome == "dead_letter":
        task.retry_count = bound_test_runtime.settings.codeagent_max_retries
        setup.commit()

    def run_workflow(db, claimed_task, **kwargs):
        workflow_started.set()
        assert release_workflow.wait(timeout=5)
        db.expire(claimed_task)
        db.refresh(claimed_task)
        assert claimed_task.execution_claim_id == "claim-b"
        if outcome == "terminal_failure":
            raise codeagent_worker.TerminalWorkflowError("terminal")
        if outcome in {"retry_failure", "dead_letter"}:
            raise RuntimeError("retry")
        return {"plan": [], "findings": [], "final_report": "stale result"}

    if outcome == "waiting_confirmation":
        from app.services.codeagent_agent_runtime import AgentEvent

        class WaitingRuntime:
            def __init__(self, **kwargs):
                pass

            def run(self, request):
                yield AgentEvent("workflow_started", "workflow", "started", {})
                yield AgentEvent(
                    "human_confirm_required",
                    "planner",
                    "waiting",
                    {
                        "stop_reason": "waiting_confirmation",
                        "result": {"status": "human_confirm_required"},
                    },
                )

        class RefreshingSink:
            def __init__(self, db, **kwargs):
                self.db = db

            def persist(self, claimed_task, event):
                # The real DatabaseEventSink commits each unstaged event. Release
                # its task lock before this test simulates a later takeover.
                self.db.commit()
                if event.event != "human_confirm_required":
                    return
                workflow_started.set()
                assert release_workflow.wait(timeout=5)
                self.db.expire(claimed_task)
                self.db.refresh(claimed_task)
                assert claimed_task.execution_claim_id == "claim-b"

        monkeypatch.setattr(codeagent_worker, "AgentRuntime", WaitingRuntime)
        monkeypatch.setattr(codeagent_worker, "DatabaseEventSink", RefreshingSink)
    else:
        monkeypatch.setattr(
            codeagent_worker,
            "_run_workflow_with_event_persistence",
            run_workflow,
        )
    monkeypatch.setattr(codeagent_worker, "create_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(codeagent_worker, "schedule_codeagent_task_retry", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        codeagent_worker,
        "push_codeagent_task_to_dlq",
        lambda task_id, *args, **kwargs: dlq_calls.append(task_id),
    )
    monkeypatch.setattr(codeagent_worker, "uuid", SimpleNamespace(uuid4=lambda: "claim-a"))
    runtime = replace(bound_test_runtime, session_factory=factory)
    message = CodeAgentQueueMessage(
        message_id=f"takeover-{outcome}",
        task_id=task.id,
        source="test",
    )

    def process() -> bool:
        with bind_runtime(runtime):
            return codeagent_worker.process_queue_message(message)

    with caplog.at_level(logging.WARNING), ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(process)
        assert workflow_started.wait(timeout=5)
        takeover_db = factory()
        current = takeover_db.query(CodeAgentTask).filter_by(id=task.id).one()
        transition_codeagent_task(
            takeover_db,
            task.id,
            expected_version=current.state_version,
            allowed_statuses={"running"},
            next_status="running",
            updates={"execution_claim_id": "claim-b"},
        )
        release_workflow.set()
        assert future.result(timeout=5) is False

    verification_db = factory()
    persisted = verification_db.query(CodeAgentTask).filter_by(id=task.id).one()
    assert persisted.status == "running"
    assert persisted.execution_claim_id == "claim-b"
    assert dlq_calls == []
    conflicts = [
        record
        for record in caplog.records
        if getattr(record, "event", "") == "worker_task_state_conflict"
        and getattr(record, "task_id", "") == task.id
    ]
    assert len(conflicts) == 1
    assert conflicts[0].attempt == 1
