from app.services import codeagent_mcp_tools
from app.services.codeagent_mcp_tools import (
    execute_mcp_tool,
    list_mcp_tools,
)
from app.services.codeagent_tool_runtime import RuntimeToolResult


def test_registers_required_mcp_tools() -> None:
    names = {tool.name for tool in list_mcp_tools()}

    assert {
        "search_knowledge_base",
        "web_search_engine",
        "grep_search_pattern",
        "view_source_code",
        "fetch_latest_logs",
    }.issubset(names)


def test_search_knowledge_base_wraps_existing_retrieval(monkeypatch) -> None:
    def fake_retrieve(query: str, retrieval_scopes: list[str], top_k: int = 5) -> list[dict[str, object]]:
        return [
            {
                "citation": "docs/example.md:1",
                "title": "Example",
                "content": query,
                "score": 0.9,
                "scopes": retrieval_scopes,
                "top_k": top_k,
            }
        ]

    monkeypatch.setattr(codeagent_mcp_tools, "retrieve_context_for_scopes", fake_retrieve)

    result = execute_mcp_tool("search_knowledge_base", {"query": "422 validation"})

    assert result.tool_name == "search_knowledge_base"
    assert result.status == "success"
    assert result.result["hit_count"] == 1
    assert result.result["hits"][0]["content"] == "422 validation"
    assert "code" in result.result["hits"][0]["scopes"]


def test_web_search_engine_scores_external_technical_results(monkeypatch) -> None:
    def fake_duckduckgo_search(query: str) -> list[dict[str, object]]:
        return [
            {
                "title": "FastAPI 422 validation error GitHub Issue",
                "url": "https://github.com/tiangolo/fastapi/issues/123",
                "snippet": "FastAPI 422 validation error happens when the request body does not match the schema.",
            }
        ]

    monkeypatch.setattr(codeagent_mcp_tools, "_duckduckgo_search", fake_duckduckgo_search)

    result = execute_mcp_tool("web_search_engine", {"query": "FastAPI 422 validation error"})

    assert result.tool_name == "web_search_engine"
    assert result.status == "success"
    assert result.result["result_count"] == 1
    assert result.result["max_score"] >= 0.75
    assert result.result["results"][0]["source"] == "github"


def test_grep_search_pattern_finds_repository_symbols() -> None:
    result = execute_mcp_tool("grep_search_pattern", {"pattern": "class AgentRuntime"})

    assert result.status == "success"
    assert result.result["match_count"] >= 1
    assert any("codeagent_agent_runtime.py" in item["file_path"] for item in result.result["matches"])


def test_view_source_code_reads_bounded_workspace_snippet() -> None:
    result = execute_mcp_tool(
        "view_source_code",
        {"file_path": "app/services/codeagent_agent_runtime.py", "line_start": 1, "line_end": 8},
    )

    assert result.status == "success"
    assert result.result["file_path"].endswith("app/services/codeagent_agent_runtime.py")
    assert 1 <= len(result.result["lines"]) <= 8
    assert result.result["lines"][0]["line_number"] == 1


def test_fetch_latest_logs_wraps_runtime_log_query(monkeypatch) -> None:
    def fake_query_logs(**kwargs) -> RuntimeToolResult:
        return RuntimeToolResult(
            status="success",
            summary="Matched 1 log entries.",
            data={
                "logs": [
                    {
                        "service": "api",
                        "message": "Request validation failed",
                        "api_path": "/api/v1/code-agent/tasks",
                    }
                ]
            },
        )

    monkeypatch.setattr(codeagent_mcp_tools, "query_logs", fake_query_logs)

    result = execute_mcp_tool(
        "fetch_latest_logs",
        {
            "service_name": "api",
            "lines": 10,
            "filter_keyword": "/api/v1/code-agent/tasks",
        },
    )

    assert result.status == "success"
    assert result.result["service_name"] == "api"
    assert result.result["logs"][0]["message"] == "Request validation failed"


def test_deepresearch_mcp_result_exposes_rag_degradation(monkeypatch) -> None:
    monkeypatch.setattr(
        codeagent_mcp_tools,
        "run_deepresearch_retrieval",
        lambda **kwargs: {
            "retrieved_context": [],
            "research_evidence": [],
            "retrieval_quality": {"status": "insufficient"},
            "rag_status": "unavailable",
            "rag_degradation_reason": "timeout",
            "rag_trace": {},
            "rag_attempted": True,
            "fallback_strategy": "local_keyword",
            "workflow_status": "context_retrieved",
        },
    )

    result = execute_mcp_tool(
        "deepresearch_retrieval",
        {"user_query": "knowledge", "retrieval_scopes": ["docs"]},
    )

    assert result.status == "success"
    assert result.result["rag_status"] == "unavailable"
    assert "RAG unavailable" in result.result["summary"]


def test_deepresearch_mcp_result_summarizes_usable_degraded_rag(monkeypatch) -> None:
    monkeypatch.setattr(
        codeagent_mcp_tools,
        "run_deepresearch_retrieval",
        lambda **kwargs: {
            "rag_status": "degraded",
            "rag_degradation_reason": "rerank_failed",
            "rag_trace": {"retrieval_mode": "bm25", "rerank_applied": False},
            "rag_attempted": True,
            "fallback_strategy": None,
            "workflow_status": "context_retrieved",
        },
    )

    result = execute_mcp_tool(
        "deepresearch_retrieval",
        {"user_query": "knowledge", "retrieval_scopes": ["docs"]},
    )

    assert result.status == "success"
    assert result.result["rag_status"] == "degraded"
    assert "degraded" in result.result["summary"]
