from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db.models import CodeAgentTask, CodeAgentToolCall, ChatSession
from app.services.codeagent_context_trust import (
    clear_context_trust_cache,
    evaluate_context_trust,
)


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _task(db) -> CodeAgentTask:
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.flush()
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="context trust",
        agent_name="general",
        tenant_id="tenant-a",
        permission_tags=["public"],
    )
    db.add(task)
    db.commit()
    return task


def _call(
    db,
    task: CodeAgentTask,
    call_id: str,
    tool_name: str,
    *,
    status: str,
    result_trust: str | None,
    created_at: datetime,
) -> CodeAgentToolCall:
    call = CodeAgentToolCall(
        tenant_id=task.tenant_id,
        task_id=task.id,
        session_id=task.session_id,
        tool_call_id=call_id,
        requested_by=task.requested_by,
        agent_name=task.agent_name,
        tool_name=tool_name,
        permission_tags=list(task.permission_tags),
        status=status,
        arguments_hash=call_id,
        normalized_arguments={},
        policy_version="test",
        permission_action="allow",
        result_summary={},
        result_trust=result_trust,
        created_at=created_at,
        updated_at=created_at,
    )
    db.add(call)
    db.commit()
    return call


def test_first_succeeded_untrusted_result_is_the_context_boundary() -> None:
    clear_context_trust_cache()
    db = _db()
    task = _task(db)
    started = datetime(2026, 8, 11, tzinfo=timezone.utc)
    _call(db, task, "trusted-1", "read_file", status="succeeded", result_trust="trusted", created_at=started)
    _call(db, task, "untrusted-1", "web_search_engine", status="succeeded", result_trust="untrusted", created_at=started + timedelta(seconds=1))
    _call(db, task, "blocked-2", "ticket_query", status="succeeded", result_trust="blocked", created_at=started + timedelta(seconds=2))

    state = evaluate_context_trust(db, task.id)

    assert state.context_is_trusted is False
    assert state.boundary_tool_call_id == "untrusted-1"
    assert state.boundary_tool_name == "web_search_engine"


def test_failed_denied_and_legacy_null_rows_do_not_contaminate() -> None:
    clear_context_trust_cache()
    db = _db()
    task = _task(db)
    started = datetime(2026, 8, 11, tzinfo=timezone.utc)
    _call(db, task, "failed", "web_search_engine", status="failed", result_trust="untrusted", created_at=started)
    _call(db, task, "denied", "ticket_query", status="denied", result_trust="blocked", created_at=started + timedelta(seconds=1))
    _call(db, task, "legacy", "readonly_sql_query", status="succeeded", result_trust=None, created_at=started + timedelta(seconds=2))

    state = evaluate_context_trust(db, task.id)

    assert state.context_is_trusted is True
    assert state.boundary_tool_call_id is None
    assert state.boundary_tool_name is None


def test_cache_reuses_state_until_successful_ledger_projection_changes() -> None:
    clear_context_trust_cache()
    db = _db()
    task = _task(db)
    started = datetime(2026, 8, 11, tzinfo=timezone.utc)
    call = _call(db, task, "call-1", "read_file", status="succeeded", result_trust="trusted", created_at=started)

    first = evaluate_context_trust(db, task.id)
    cached = evaluate_context_trust(db, task.id)
    call.result_trust = "untrusted"
    call.updated_at = started + timedelta(seconds=10)
    db.commit()
    changed = evaluate_context_trust(db, task.id)

    assert cached is first
    assert changed is not first
    assert changed.context_is_trusted is False
    assert changed.boundary_tool_call_id == "call-1"


def test_disabled_context_trust_returns_trusted_without_ledger_state() -> None:
    clear_context_trust_cache()
    db = _db()
    task = _task(db)

    state = evaluate_context_trust(db, task.id, enabled=False)

    assert state.context_is_trusted is True
    assert state.boundary_tool_call_id is None
