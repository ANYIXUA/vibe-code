import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

from app.services.codeagent_mcp_tools import execute_mcp_tool, list_mcp_tools
from app.services.codeagent_tools import list_tool_specs
from app.services.codeagent_mcp_client import call_codeagent_mcp_tool
from app.services.codeagent_mcp_tools import (
    CODEAGENT_EXECUTION_CONTEXT_KEY,
    CODEAGENT_MCP_DEADLINE_KEY,
)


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


def test_governed_tools_execute_through_mcp_registry() -> None:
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

    assert registry_names - {"get_tool_result"} == server_names
    assert create_mcp_server() is not None

    read_file = next(tool for tool in build_tool_catalog() if tool["name"] == "read_file")
    server_properties = read_file["input_schema"]["properties"]
    assert CODEAGENT_EXECUTION_CONTEXT_KEY in server_properties
    assert CODEAGENT_MCP_DEADLINE_KEY in server_properties
    public_read_file = next(tool for tool in list_mcp_tools() if tool.name == "read_file")
    assert CODEAGENT_EXECUTION_CONTEXT_KEY not in public_read_file.input_schema["properties"]
    assert CODEAGENT_MCP_DEADLINE_KEY not in public_read_file.input_schema["properties"]


def test_mcp_client_calls_independent_stdio_server(
    monkeypatch,
    unshadowed_runtime_environment,
    poison_dotenv_directory,
) -> None:
    from app.services import codeagent_mcp_client

    monkeypatch.chdir(poison_dotenv_directory.parent)
    monkeypatch.setattr(codeagent_mcp_client, "PROJECT_ROOT", poison_dotenv_directory)
    monkeypatch.setattr(
        codeagent_mcp_client,
        "mcp_server_environment",
        lambda: dict(unshadowed_runtime_environment),
    )
    result = call_codeagent_mcp_tool("error_code_query", {"error_code": "422"})

    assert result.tool_name == "error_code_query"
    assert result.payload == {"error_code": "422"}
    assert result.status == "success"
    assert result.result["data"]["error_code"] == "422"
