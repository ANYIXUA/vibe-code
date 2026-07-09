from app.services.codeagent_mcp_tools import execute_mcp_tool, list_mcp_tools
from app.services.codeagent_tools import list_tool_specs
from app.services import codeagent_workflow
from app.services.codeagent_mcp_client import call_codeagent_mcp_tool
from app.services.codeagent_mcp_tools import MCPToolResult


EXPECTED_INFRA_TOOLS = {
    "search_knowledge_base",
    "deepresearch_retrieval",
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


def test_workflow_mcp_node_calls_mcp_client_not_local_executor(monkeypatch) -> None:
    def forbidden_local_call(*args, **kwargs):
        raise AssertionError("workflow must not call the local MCP registry directly")

    def fake_mcp_client(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={"status": "success", "summary": "called through MCP service"},
        )

    monkeypatch.setattr(codeagent_workflow, "execute_mcp_tool", forbidden_local_call, raising=False)
    monkeypatch.setattr(codeagent_workflow, "call_codeagent_mcp_tool", fake_mcp_client, raising=False)

    result = codeagent_workflow.execute_mcp_tool_node(
        {
            "next_mcp_tool": {"name": "search_knowledge_base", "payload": {"query": "422"}},
            "mcp_tool_calls": [],
            "mcp_iterations": 0,
        }
    )

    assert result["mcp_tool_calls"][0]["tool_name"] == "search_knowledge_base"
    assert result["mcp_tool_calls"][0]["result"]["summary"] == "called through MCP service"


def test_legacy_tool_executor_calls_mcp_client_not_runtime_functions(monkeypatch) -> None:
    def forbidden_runtime_call(*args, **kwargs):
        raise AssertionError("legacy tool execution must go through MCP service")

    def fake_mcp_client(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={"status": "success", "summary": "422 via MCP", "data": {"error_code": "422"}},
        )

    monkeypatch.setattr(codeagent_workflow, "query_error_code", forbidden_runtime_call, raising=False)
    monkeypatch.setattr(codeagent_workflow, "call_codeagent_mcp_tool", fake_mcp_client, raising=False)

    result = codeagent_workflow.tool_executor_node(
        {
            "user_query": "接口 /api/v1/code-agent/tasks 报错 422，帮我排查",
            "agent_name": "general",
            "user_role": "admin",
        }
    )

    error_tool = next(item for item in result["tool_results"] if item["tool"] == "error_code_query")
    assert error_tool["status"] == "success"
    assert error_tool["result"]["summary"] == "422 via MCP"


def test_code_analyst_uses_mcp_client_for_code_index(monkeypatch) -> None:
    def forbidden_local_call(*args, **kwargs):
        raise AssertionError("code index lookups must go through MCP service")

    def fake_mcp_client(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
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

    monkeypatch.setattr(codeagent_workflow, "search_symbols", forbidden_local_call, raising=False)
    monkeypatch.setattr(codeagent_workflow, "build_call_graph", forbidden_local_call, raising=False)
    monkeypatch.setattr(codeagent_workflow, "call_codeagent_mcp_tool", fake_mcp_client)

    result = codeagent_workflow.code_analyst_node(
        {"user_query": "CodeAgentState", "retrieved_context": [], "mcp_tool_calls": []}
    )

    assert result["code_refs"][0]["symbol"] == "CodeAgentState"
    trace_names = [item["tool_name"] for item in result["mcp_tool_calls"]]
    assert trace_names == ["code_symbol_search", "call_graph_query"]


def test_context_retrieval_uses_mcp_client_not_local_retrieval(monkeypatch) -> None:
    def forbidden_local_retrieval(*args, **kwargs):
        raise AssertionError("RAG retrieval must go through MCP service")

    def fake_mcp_client(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        assert tool_name == "deepresearch_retrieval"
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={
                "retrieved_context": [
                    {
                        "source_type": "docs",
                        "title": "MCP retrieval",
                        "citation": "docs/example.md:1",
                        "match_reason": "test",
                    }
                ],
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

    monkeypatch.setattr(codeagent_workflow, "run_deepresearch_retrieval", forbidden_local_retrieval, raising=False)
    monkeypatch.setattr(codeagent_workflow, "call_codeagent_mcp_tool", fake_mcp_client)

    result = codeagent_workflow.context_retrieval_node(
        {
            "user_query": "MCP retrieval evidence",
            "intent": "code_explain",
            "normalized_query": "mcp retrieval evidence",
            "retrieval_scopes": ["docs"],
            "task_plan": ["collect evidence"],
            "mcp_tool_calls": [],
        }
    )

    assert result["workflow_status"] == "context_retrieved"
    assert result["retrieved_context"][0]["title"] == "MCP retrieval"
    assert result["mcp_tool_calls"][0]["tool_name"] == "deepresearch_retrieval"
