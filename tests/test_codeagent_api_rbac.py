import pytest
pytestmark = pytest.mark.usefixtures("bound_test_runtime")
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes.code_agent import (
    ReadonlySqlExecutionRequest,
    clear_codeagent_retrieval_cache,
    execute_sql_tool_request,
    list_tools,
)
from app.db.base import Base


def _make_test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def test_auditor_cannot_execute_readonly_sql_tool() -> None:
    db = _make_test_db()
    payload = ReadonlySqlExecutionRequest(sql="select 1", human_confirmed=True)

    with pytest.raises(HTTPException) as exc:
        execute_sql_tool_request(payload, current_user={"username": "auditor", "role": "auditor"}, db=db)

    assert exc.value.status_code == 403


def test_non_admin_cannot_clear_retrieval_cache() -> None:
    with pytest.raises(HTTPException) as exc:
        clear_codeagent_retrieval_cache(current_user={"username": "dev", "role": "developer"})

    assert exc.value.status_code == 403


def test_tools_endpoint_includes_role_permissions_and_domains() -> None:
    response = list_tools(current_user={"username": "dev", "role": "developer"})
    tools = {tool["name"]: tool for tool in response["tools"]}

    assert tools["search_code"]["access"]["action"] == "allow"
    assert tools["search_code"]["access"]["domain"] == "code_docs"
    assert tools["readonly_sql_query"]["access"]["action"] == "deny"
    assert tools["readonly_sql_query"]["access"]["domain"] == "database"
