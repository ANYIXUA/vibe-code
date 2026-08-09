from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.dependencies import auth as auth_dependency
from app.api.routes.code_agent import CodeAgentTaskRequest, queue_codeagent_task
from app.core.config import Settings
from app.core.runtime import bind_runtime
from app.core.security import create_access_token
from app.db.base import Base
from app.db.models import (
    AgentToolAuditLog,
    ChatSession,
    CodeAgentAuditOutbox,
    CodeAgentTask,
    CodeAgentTaskCheckpoint,
    CodeAgentTaskEvent,
    CodeAgentToolCall,
    UserAccount,
)
from app.services.codeagent_tool_audit import audit_workflow_tool_decision


pytestmark = pytest.mark.usefixtures("bound_test_runtime")
from app.services.persistence import (
    count_owned_codeagent_tasks_by_status,
    create_codeagent_task_event,
    get_owned_task,
    list_codeagent_task_events,
    list_owned_codeagent_tasks,
)


def _make_test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def test_control_plane_models_persist_tenant_permission_and_runtime_facts() -> None:
    db = _make_test_db()
    user = UserAccount(
        username="alice",
        password_hash="hash",
        role="developer",
        tenant_id="tenant-a",
        permission_tags=["public", "OPS_L2"],
    )
    session = ChatSession(owner_username="alice", tenant_id="tenant-a", title="control plane")
    db.add_all([user, session])
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="排查 500",
        tenant_id="tenant-a",
        permission_tags=["public", "OPS_L2"],
        runtime_version="planner-executor-v1",
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    tool_call = CodeAgentToolCall(
        tenant_id="tenant-a",
        task_id=task.id,
        session_id=session.id,
        tool_call_id="call-1",
        requested_by="alice",
        agent_name="debugger",
        tool_name="log_query",
        permission_tags=["public", "OPS_L2"],
        status="received",
        arguments_hash="hash-a",
        normalized_arguments={"trace_id": "trace-1"},
        policy_version="rbac-v1",
        permission_action="ask",
    )
    outbox = CodeAgentAuditOutbox(
        tenant_id="tenant-a",
        permission_tags=["public", "OPS_L2"],
        aggregate_type="tool_call",
        aggregate_id="call-1",
        event_type="tool_call.received",
        payload={"tool_name": "log_query"},
        status="pending",
        attempt_count=0,
        available_at=datetime.now(timezone.utc),
    )
    db.add_all([tool_call, outbox])
    db.commit()
    db.refresh(tool_call)
    checkpoint = CodeAgentTaskCheckpoint(
        tenant_id="tenant-a",
        permission_tags=["public", "OPS_L2"],
        task_id=task.id,
        checkpoint_version=1,
        state={"status": "waiting_confirmation"},
        pending_tool_call_id=tool_call.id,
    )
    db.add(checkpoint)
    db.commit()

    assert user.tenant_id == "tenant-a"
    assert user.permission_tags == ["public", "OPS_L2"]
    assert task.runtime_version == "planner-executor-v1"
    assert tool_call.normalized_arguments == {"trace_id": "trace-1"}
    assert checkpoint.pending_tool_call_id == tool_call.id
    assert outbox.payload["tool_name"] == "log_query"


def test_task_event_and_audit_copy_task_tenant_boundary() -> None:
    db = _make_test_db()
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="排查日志",
        tenant_id="tenant-a",
        permission_tags=["public", "OPS_L2"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    event = create_codeagent_task_event(
        db,
        task,
        {"sequence": 1, "event": "workflow_started", "stage": "workflow"},
    )
    audit = audit_workflow_tool_decision(
        db=db,
        requested_by="alice",
        task_id=task.id,
        session_id=session.id,
        tenant_id=task.tenant_id,
        permission_tags=task.permission_tags,
        payload={
            "tool": "log_query",
            "status": "requires_human_confirm",
            "risk_level": "medium",
        },
    )

    assert isinstance(event, CodeAgentTaskEvent)
    assert event.tenant_id == "tenant-a"
    assert event.permission_tags == ["public", "OPS_L2"]
    assert isinstance(audit, AgentToolAuditLog)
    assert audit.tenant_id == "tenant-a"
    assert audit.permission_tags == ["public", "OPS_L2"]


def test_queue_task_copies_authenticated_boundary_to_session_and_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _make_test_db()
    monkeypatch.setattr("app.api.routes.code_agent.enqueue_codeagent_task", lambda *args, **kwargs: "1-0")

    response = queue_codeagent_task(
        CodeAgentTaskRequest(query="解释 planner_node", agent="general"),
        current_user={
            "username": "alice",
            "role": "developer",
            "tenant_id": "tenant-a",
            "permission_tags": ["public", "OPS_L2"],
        },
        db=db,
    )

    session = db.query(ChatSession).one()
    task = db.query(CodeAgentTask).one()
    assert response["task"]["runtime_version"] == "dynamic-agent-v1"
    assert session.tenant_id == "tenant-a"
    assert task.tenant_id == "tenant-a"
    assert task.permission_tags == ["public", "OPS_L2"]
    assert task.runtime_version == "dynamic-agent-v1"


def test_queue_task_preserves_explicit_empty_permission_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _make_test_db()
    monkeypatch.setattr("app.api.routes.code_agent.enqueue_codeagent_task", lambda *args, **kwargs: "1-0")

    queue_codeagent_task(
        CodeAgentTaskRequest(query="解释 planner_node", agent="general"),
        current_user={
            "username": "alice",
            "role": "developer",
            "tenant_id": "tenant-a",
            "permission_tags": [],
        },
        db=db,
    )

    assert db.query(CodeAgentTask).one().permission_tags == []


def test_queue_task_rejects_same_owner_session_from_another_tenant() -> None:
    db = _make_test_db()
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.refresh(session)

    with pytest.raises(HTTPException) as exc:
        queue_codeagent_task(
            CodeAgentTaskRequest(query="解释 planner_node", session_id=session.id),
            current_user={
                "username": "alice",
                "role": "developer",
                "tenant_id": "tenant-b",
                "permission_tags": ["public"],
            },
            db=db,
        )

    assert exc.value.status_code == 404


def test_task_reads_and_events_require_matching_tenant_even_for_same_owner() -> None:
    db = _make_test_db()
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="tenant isolated task",
        tenant_id="tenant-a",
        permission_tags=["public"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    create_codeagent_task_event(
        db,
        task,
        {"sequence": 1, "event": "workflow_started", "stage": "workflow"},
    )

    assert get_owned_task(db, task.id, "alice", tenant_id="tenant-b") is None
    assert list_owned_codeagent_tasks(db, "alice", tenant_id="tenant-b") == []
    assert list_codeagent_task_events(db, task.id, "alice", tenant_id="tenant-b") == []
    assert count_owned_codeagent_tasks_by_status(db, "alice", tenant_id="tenant-b") == {
        "queued": 0,
        "running": 0,
        "completed": 0,
        "failed": 0,
    }


def test_task_status_counts_exclude_soft_deleted_tasks() -> None:
    db = _make_test_db()
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.add_all(
        [
            CodeAgentTask(
                session_id=session.id,
                requested_by="alice",
                topic="visible task",
                tenant_id="tenant-a",
                status="running",
            ),
            CodeAgentTask(
                session_id=session.id,
                requested_by="alice",
                topic="deleted task",
                tenant_id="tenant-a",
                status="failed",
                is_deleted=True,
            ),
        ]
    )
    db.commit()

    assert count_owned_codeagent_tasks_by_status(
        db,
        "alice",
        tenant_id="tenant-a",
    ) == {
        "queued": 0,
        "running": 1,
        "completed": 0,
        "failed": 0,
    }


def test_authenticated_user_returns_stored_tenant_and_permission_tags(
    monkeypatch: pytest.MonkeyPatch,
    bound_test_runtime,
) -> None:
    db = _make_test_db()
    settings = Settings(jwt_secret_key="golden-control-plane-secret-key")
    user = UserAccount(
        username="alice",
        password_hash="hash",
        role="developer",
        tenant_id="tenant-a",
        permission_tags=["public", "OPS_L2"],
    )
    db.add(user)
    db.commit()
    token = create_access_token("alice", settings, role="developer")

    runtime = replace(bound_test_runtime, settings=settings)
    with bind_runtime(runtime):
        current_user = auth_dependency.get_current_user(token=token, db=db)

    assert current_user == {
        "username": "alice",
        "role": "developer",
        "tenant_id": "tenant-a",
        "permission_tags": ["public", "OPS_L2"],
    }
