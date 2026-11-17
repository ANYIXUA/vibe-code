from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.core.runtime import bind_runtime
from app.db.models import (
    AgentToolAuditLog,
    ChatSession,
    CodeAgentAuditOutbox,
    CodeAgentTask,
    CodeAgentToolCall,
)


pytestmark = pytest.mark.usefixtures("bound_test_runtime")
from app.services.codeagent_audit_outbox import flush_audit_outbox
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_gateway import ToolCallContext, ToolCallRequest, ToolPolicyGateway


def _make_test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _make_task(db) -> CodeAgentTask:
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="outbox test",
        agent_name="general",
        tenant_id="tenant-a",
        permission_tags=["public"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _execute_allowed_call(db, task: CodeAgentTask) -> None:
    gateway = ToolPolicyGateway(
        db=db,
        mcp_call=lambda name, args: MCPToolResult(
            tool_name=name,
            payload=args,
            status="success",
            result={"status": "success", "summary": "done"},
        ),
    )
    gateway.execute(
        ToolCallRequest(
            tool_call_id="call-1",
            context=ToolCallContext(
                task_id=task.id,
                session_id=task.session_id,
                tenant_id=task.tenant_id,
                permission_tags=tuple(task.permission_tags),
                requested_by=task.requested_by,
                user_role="developer",
                agent_name=task.agent_name,
            ),
            tool_name="search_code",
            arguments={"query": "gateway"},
        )
    )


def test_gateway_decision_and_outbox_are_atomic(monkeypatch) -> None:
    db = _make_test_db()
    task = _make_task(db)
    real_commit = db.commit

    def fail_commit() -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        _execute_allowed_call(db, task)
    monkeypatch.setattr(db, "commit", real_commit)
    db.rollback()

    assert db.query(CodeAgentAuditOutbox).count() == 0
    assert db.query(CodeAgentToolCall).count() == 0


def test_flush_audit_outbox_is_batched_and_idempotent() -> None:
    db = _make_test_db()
    task = _make_task(db)
    _execute_allowed_call(db, task)
    pending = db.query(CodeAgentAuditOutbox).filter_by(status="pending").count()

    first = flush_audit_outbox(db, batch_size=100)
    second = flush_audit_outbox(db, batch_size=100)

    assert pending == 2
    assert first == 2
    assert second == 0
    assert db.query(AgentToolAuditLog).count() == 2
    assert db.query(CodeAgentAuditOutbox).filter_by(status="published").count() == 2


def test_flush_audit_outbox_respects_batch_size() -> None:
    db = _make_test_db()
    now = datetime.now(timezone.utc)
    db.add_all(
        [
            CodeAgentAuditOutbox(
                tenant_id="tenant-a",
                permission_tags=["public"],
                aggregate_type="tool_call",
                aggregate_id=f"call-{index}",
                event_type="tool_execution.completed",
                payload={
                    "requested_by": "alice",
                    "tool_name": "search_code",
                    "action": "execute",
                    "risk_level": "T1",
                    "status": "succeeded",
                    "input_summary": {"query": str(index)},
                    "output_summary": {"summary": "ok"},
                },
                status="pending",
                attempt_count=0,
                available_at=now,
            )
            for index in range(105)
        ]
    )
    db.commit()

    assert flush_audit_outbox(db, batch_size=100) == 100
    assert db.query(CodeAgentAuditOutbox).filter_by(status="pending").count() == 5
    assert db.query(AgentToolAuditLog).count() == 100


def test_worker_recovery_cycle_flushes_outbox(monkeypatch, bound_test_runtime) -> None:
    from app.workers import codeagent_worker
    monkeypatch.setattr(codeagent_worker, "reconcile_side_effects", lambda db, **kwargs: {})
    monkeypatch.setattr(codeagent_worker, "flush_task_dispatch_outbox", lambda db, **kwargs: 0)
    monkeypatch.setattr(codeagent_worker, "reclaim_expired_attachments", lambda db, settings: None)

    class FakeDb:
        closed = False

        def close(self) -> None:
            self.closed = True

    db = FakeDb()
    calls: list[tuple[object, int]] = []
    monkeypatch.setattr(codeagent_worker, "_recover_scheduled_retries", lambda: None)
    monkeypatch.setattr(codeagent_worker, "_recover_stale_tasks", lambda: None)
    monkeypatch.setattr(
        codeagent_worker,
        "flush_audit_outbox",
        lambda active_db, batch_size: calls.append((active_db, batch_size)) or 2,
    )

    runtime = replace(bound_test_runtime, session_factory=lambda: db)
    with bind_runtime(runtime):
        codeagent_worker._run_recovery_cycle()

    assert calls == [(db, runtime.settings.codeagent_recovery_batch_size)]
    assert db.closed is True
