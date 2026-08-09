from __future__ import annotations

from dataclasses import replace

import pytest
pytestmark = pytest.mark.usefixtures("bound_test_runtime")
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask, CodeAgentToolCall
from app.services.codeagent_mcp_tools import MCPToolResult, list_mcp_tools
from app.services.codeagent_tool_gateway import (
    ToolCallContext,
    ToolCallRequest,
    ToolPolicyGateway,
    get_tool_risk_tier,
)


class FakeMCP:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def __call__(self, tool_name: str, arguments: dict[str, object]) -> MCPToolResult:
        self.calls.append((tool_name, dict(arguments)))
        return MCPToolResult(
            tool_name=tool_name,
            payload=dict(arguments),
            status="success",
            result={"status": "success"},
        )


def _fixture():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="invalid input test",
        tenant_id="tenant-a",
        permission_tags=["public"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    request = ToolCallRequest(
        tool_call_id="invalid-call",
        context=ToolCallContext(
            task_id=task.id,
            session_id=task.session_id,
            tenant_id=task.tenant_id,
            permission_tags=("public",),
            requested_by="alice",
            user_role="developer",
            agent_name="general",
        ),
        tool_name="search_code",
        arguments={"query": "planner"},
    )
    return db, request


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"query": ""},
        {"query": 7},
        {"query": "x" * 20001},
        {"query": "planner", "unknown": "x"},
    ],
)
def test_invalid_arguments_never_reach_mcp(arguments: dict[str, object]) -> None:
    db, request = _fixture()
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)

    observation = gateway.execute(replace(request, arguments=arguments))

    assert observation.status == "invalid_arguments"
    assert observation.error_code == "INVALID_TOOL_ARGUMENTS"
    assert fake_mcp.calls == []
    assert db.query(CodeAgentToolCall).count() == 0


def test_unknown_tool_is_rejected_before_ledger_or_mcp() -> None:
    db, request = _fixture()
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)

    observation = gateway.execute(replace(request, tool_name="not_registered"))

    assert observation.status == "invalid_request"
    assert observation.error_code == "UNKNOWN_TOOL"
    assert fake_mcp.calls == []
    assert db.query(CodeAgentToolCall).count() == 0


def test_every_registered_mcp_schema_is_closed_and_bounded() -> None:
    for tool in list_mcp_tools():
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        for property_schema in schema["properties"].values():
            property_type = property_schema.get("type")
            types = property_type if isinstance(property_type, list) else [property_type]
            if "string" in types:
                assert int(property_schema["maxLength"]) <= 20000
            if "array" in types:
                assert int(property_schema["maxItems"]) <= 100
            if "integer" in types:
                assert "minimum" in property_schema
                assert "maximum" in property_schema


def test_registered_tools_have_explicit_risk_tiers() -> None:
    assert get_tool_risk_tier("search_code") == "T1"
    assert get_tool_risk_tier("log_query") == "T2"
    assert get_tool_risk_tier("readonly_sql_query") == "T3"
