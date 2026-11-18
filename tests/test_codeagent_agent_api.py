import pytest
pytestmark = pytest.mark.usefixtures("bound_test_runtime")
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes.code_agent import CodeAgentTaskRequest, list_codeagent_agents, queue_codeagent_task
from app.db.base import Base
from app.db.models import ChatSession
from app.services.persistence import create_codeagent_task


def _make_test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def test_task_request_accepts_agent_name() -> None:
    payload = CodeAgentTaskRequest(query="接口 422 排查", agent="debugger")

    assert payload.agent == "debugger"


def test_task_persists_selected_agent() -> None:
    db = _make_test_db()
    session = ChatSession(owner_username="alice", title="agent test")
    db.add(session)
    db.commit()
    db.refresh(session)

    task = create_codeagent_task(db, session.id, "alice", "接口 422 排查", agent_name="debugger")

    assert task.agent_name == "debugger"


def test_root_task_owns_its_sandbox_binding() -> None:
    db = _make_test_db()
    session = ChatSession(owner_username="alice", title="sandbox root")
    db.add(session)
    db.commit()
    db.refresh(session)

    task = create_codeagent_task(db, session.id, "alice", "inspect repository")

    assert task.parent_task_id is None
    assert task.sandbox_binding_id == task.id


def test_agents_endpoint_returns_default_and_profiles_for_admin() -> None:
    response = list_codeagent_agents(current_user={"username": "alice", "role": "admin"})

    assert response["default_agent"] == "general"
    assert {agent["name"] for agent in response["agents"]} >= {"debugger", "reviewer", "sql_analyst"}


def test_agents_endpoint_filters_profiles_by_role() -> None:
    response = list_codeagent_agents(current_user={"username": "alice", "role": "user"})
    agent_names = {agent["name"] for agent in response["agents"]}

    assert response["role"]["name"] == "user"
    assert "general" in agent_names
    assert "reviewer" in agent_names
    assert "sql_analyst" not in agent_names
    assert "domains" in response["role"]


def test_task_queue_rejects_agent_forbidden_by_role() -> None:
    db = _make_test_db()
    payload = CodeAgentTaskRequest(query="查数据库慢查询", agent="sql_analyst")

    with pytest.raises(HTTPException) as exc:
        queue_codeagent_task(payload, current_user={"username": "alice", "role": "user"}, db=db)

    assert exc.value.status_code == 403
    assert "cannot use agent" in str(exc.value.detail)


def test_guest_cannot_enable_web_search_via_task_api() -> None:
    db = _make_test_db()
    guest = {"username": "demo_guest", "role": "demo", "tenant_id": "demo", "permission_tags": ["public"]}
    with pytest.raises(HTTPException) as exc:
        queue_codeagent_task(CodeAgentTaskRequest(query="联网查资料", web_search=True), current_user=guest, db=db)
    assert exc.value.status_code == 403
    assert db.query(ChatSession).count() == 0
