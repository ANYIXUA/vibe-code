from __future__ import annotations

import pytest
pytestmark = pytest.mark.usefixtures("bound_test_runtime")
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes import code_agent
from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask
from app.services.persistence import create_codeagent_task


DEVELOPER = {
    "username": "alice",
    "role": "developer",
    "tenant_id": "tenant-a",
    "permission_tags": ["public", "runtime:read"],
}


def _parent_task() -> tuple[object, CodeAgentTask]:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    session = ChatSession(owner_username="alice", tenant_id="tenant-a", title="fork")
    db.add(session)
    db.commit()
    db.refresh(session)
    parent = create_codeagent_task(
        db,
        session.id,
        "alice",
        "parent task",
        agent_name="debugger",
        tenant_id="tenant-a",
        permission_tags=["public", "runtime:read"],
    )
    return db, parent


def test_fork_inherits_parent_security_session_and_sandbox_binding(monkeypatch) -> None:
    db, parent = _parent_task()
    queued: list[tuple[str, str]] = []
    monkeypatch.setattr(
        code_agent,
        "enqueue_codeagent_task",
        lambda task_id, reason: queued.append((task_id, reason)) or "1-0",
    )

    response = code_agent.fork_codeagent_task(
        parent.id,
        code_agent.ForkCodeAgentTaskRequest(query="child task"),
        current_user=DEVELOPER,
        db=db,
    )

    child = db.get(CodeAgentTask, response["task"]["task_id"])
    assert child is not None
    assert child.parent_task_id == parent.id
    assert child.sandbox_binding_id == parent.sandbox_binding_id
    assert child.session_id == parent.session_id
    assert child.requested_by == parent.requested_by
    assert child.tenant_id == parent.tenant_id
    assert child.permission_tags == parent.permission_tags
    assert child.runtime_version == parent.runtime_version
    assert child.agent_name == parent.agent_name
    assert response["task"]["parent_task_id"] == parent.id
    assert queued == [(child.id, "codeagent_fork")]


@pytest.mark.parametrize(
    "user",
    [
        {**DEVELOPER, "username": "mallory"},
        {**DEVELOPER, "tenant_id": "tenant-b"},
    ],
)
def test_fork_hides_parent_across_owner_and_tenant_boundaries(user) -> None:
    db, parent = _parent_task()

    with pytest.raises(HTTPException) as exc:
        code_agent.fork_codeagent_task(
            parent.id,
            code_agent.ForkCodeAgentTaskRequest(query="child"),
            current_user=user,
            db=db,
        )

    assert exc.value.status_code == 404


def test_fork_rejects_permission_tag_drift() -> None:
    db, parent = _parent_task()

    with pytest.raises(HTTPException) as exc:
        code_agent.fork_codeagent_task(
            parent.id,
            code_agent.ForkCodeAgentTaskRequest(query="child"),
            current_user={**DEVELOPER, "permission_tags": ["public"]},
            db=db,
        )

    assert exc.value.status_code == 403


def test_fork_rejects_soft_deleted_parent() -> None:
    db, parent = _parent_task()
    parent.is_deleted = True
    db.commit()

    with pytest.raises(HTTPException) as exc:
        code_agent.fork_codeagent_task(
            parent.id,
            code_agent.ForkCodeAgentTaskRequest(query="child"),
            current_user=DEVELOPER,
            db=db,
        )

    assert exc.value.status_code == 404


def test_fork_rejects_agent_forbidden_to_current_role() -> None:
    db, parent = _parent_task()

    with pytest.raises(HTTPException) as exc:
        code_agent.fork_codeagent_task(
            parent.id,
            code_agent.ForkCodeAgentTaskRequest(query="child", agent="sql_analyst"),
            current_user={**DEVELOPER, "role": "user"},
            db=db,
        )

    assert exc.value.status_code == 403


def test_fork_route_is_registered_as_post() -> None:
    route = next(
        route for route in code_agent.router.routes
        if route.path == "/tasks/{parent_task_id}/fork"
    )

    assert "POST" in route.methods
