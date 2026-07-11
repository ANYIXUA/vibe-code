from app.services.codeagent_mcp_tools import execute_mcp_tool, list_mcp_tools
from app.services.codeagent_tools import list_tool_specs
from app.services import codeagent_workflow
from app.services.codeagent_mcp_client import call_codeagent_mcp_tool
from app.services.codeagent_mcp_tools import MCPToolResult


EXPECTED_INFRA_TOOLS = {
    "search_knowledge_base",
    "deepresearch_retrieval",
    "web_search_engine",
    "grep_search_pattern",
    "view_source_code",
    "fetch_latest_logs",
}


def test_mcp_registry_exposes_all_project_tools() -> None:
    mcp_names = {tool.name for tool in list_mcp_tools()}
    registry_names = {str(tool["name"]) for tool in list_tool_specs()}

    assert registry_names.issubset(mcp_names)
    assert EXPECTED_INFRA_TOOLS.issubset(mcp_names)


def test_legacy_runtime_tools_execute_through_mcp_registry() -> None:
    error_result = execute_mcp_tool("error_code_query", {"error_code": "422"})
    ticket_result = execute_mcp_tool("ticket_query", {"keyword": "validation", "limit": 2})
    api_doc_result = execute_mcp_tool("api_doc_search", {"query": "code-agent tasks", "top_k": 2})

    assert error_result.status == "success"
    assert error_result.result["data"]["error_code"] == "422"
    assert ticket_result.status == "success"
    assert "tickets" in ticket_result.result["data"]
    assert api_doc_result.status == "success"
    assert "hits" in api_doc_result.result["data"]


def test_code_index_tools_execute_through_mcp_registry() -> None:
    symbol_result = execute_mcp_tool("code_symbol_search", {"query": "CodeAgentState", "top_k": 3})
    graph_result = execute_mcp_tool(
        "call_graph_query",
        {"query": "CodeAgentState", "top_k": 2, "max_related": 4},
    )

    assert symbol_result.status == "success"
    assert "symbols" in symbol_result.result
    assert graph_result.status == "success"
    assert "graph" in graph_result.result


def test_readonly_sql_mcp_tool_validates_before_execution() -> None:
    result = execute_mcp_tool(
        "readonly_sql_query",
        {"sql": "delete from user_accounts", "max_rows": 10, "human_confirmed": True},
    )

    assert result.status == "blocked"
    assert result.result["data"]["validation"]["allowed"] is False


def test_independent_mcp_server_uses_same_tool_registry() -> None:
    from app.mcp.codeagent_server import build_tool_catalog, create_mcp_server

    server_names = {tool["name"] for tool in build_tool_catalog()}
    registry_names = {tool.name for tool in list_mcp_tools()}

    assert registry_names == server_names
    assert create_mcp_server() is not None


def test_mcp_client_calls_independent_stdio_server() -> None:
    result = call_codeagent_mcp_tool("error_code_query", {"error_code": "422"})

    assert result.tool_name == "error_code_query"
    assert result.payload == {"error_code": "422"}
    assert result.status == "success"
    assert result.result["data"]["error_code"] == "422"


def test_workflow_no_longer_exposes_fixed_legacy_nodes() -> None:
    removed_nodes = {
        "context_retrieval_node",
        "code_analyst_node",
        "tool_executor_node",
        "reviewer_node",
        "writer_node",
        "execute_mcp_tool_node",
    }

    assert all(not hasattr(codeagent_workflow, name) for name in removed_nodes)


def test_executor_react_node_calls_mcp_client_for_retrieval() -> None:
    calls: list[str] = []

    def fake_mcp_client(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        calls.append(tool_name)
        if tool_name == "deepresearch_retrieval":
            return MCPToolResult(
                tool_name=tool_name,
                payload=payload,
                status="success",
                result={
                    "retrieved_context": [{"title": "MCP retrieval", "citation": "docs/example.md:1"}],
                    "research_evidence": [{"citation": "docs/example.md:1"}],
                    "research_rounds": 1,
                    "evidence_score": 0.8,
                    "gaps": [],
                    "conflicts": [],
                    "retrieval_quality": {
                        "status": "sufficient",
                        "evidence_count": 1,
                        "citation_count": 1,
                        "average_confidence": 0.8,
                    },
                },
            )
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={"status": "success", "summary": "called through MCP service"},
        )

    gateway, task = codeagent_workflow._ephemeral_gateway_context(
        requested_by="test",
        agent_name="general",
    )
    gateway.mcp_call = fake_mcp_client
    state = {
        "user_query": "SSE progress events executor evidence",
        "requested_by": "test",
        "agent_name": "general",
        "user_role": "admin",
        "task_id": task.id,
        "session_id": task.session_id,
        "tenant_id": task.tenant_id,
        "permission_tags": list(task.permission_tags),
        "tool_gateway": gateway,
    }
    state.update(codeagent_workflow.planner_node(state))

    result = codeagent_workflow.executor_react_node(state)

    assert calls == ["search_knowledge_base", "deepresearch_retrieval"]
    assert result["retrieval_quality"]["status"] == "sufficient"
    assert [item["tool_name"] for item in result["mcp_tool_calls"]] == calls


def test_executor_react_node_calls_mcp_client_for_code_index() -> None:
    calls: list[str] = []

    def fake_mcp_client(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        calls.append(tool_name)
        if tool_name == "code_symbol_search":
            return MCPToolResult(
                tool_name=tool_name,
                payload=payload,
                status="success",
                result={
                    "status": "success",
                    "summary": "symbols via MCP",
                    "symbols": [
                        {
                            "path": "app/services/codeagent_workflow.py",
                            "qualified_name": "CodeAgentState",
                            "citation": "app/services/codeagent_workflow.py:30",
                            "match_reason": "symbol match",
                        }
                    ],
                },
            )
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={"status": "success", "summary": "graph via MCP", "graph": {"nodes": [], "edges": []}},
        )

    gateway, task = codeagent_workflow._ephemeral_gateway_context(
        requested_by="test",
        agent_name="general",
    )
    gateway.mcp_call = fake_mcp_client
    state = {
        "user_query": "CodeAgentState",
        "requested_by": "test",
        "agent_name": "general",
        "user_role": "admin",
        "task_id": task.id,
        "session_id": task.session_id,
        "tenant_id": task.tenant_id,
        "permission_tags": list(task.permission_tags),
        "tool_gateway": gateway,
        "plan": [
            {
                "id": "step-code",
                "title": "Inspect code path",
                "objective": "Find code evidence.",
                "allowed_tools": ["code_symbol_search", "call_graph_query"],
                "success_criteria": ["code refs found"],
                "expected_observations": ["code_refs"],
                "risk_level": "low",
                "max_iterations": 2,
                "status": "pending",
            }
        ],
        "current_step_index": 0,
        "executor_reports": [],
        "mcp_tool_calls": [],
        "react_trace": [],
    }

    result = codeagent_workflow.executor_react_node(state)

    assert calls == ["code_symbol_search", "call_graph_query"]
    assert result["code_refs"][0]["symbol"] == "CodeAgentState"
