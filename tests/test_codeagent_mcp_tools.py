import pytest

from app.services import codeagent_mcp_tools, codeagent_retrieval
from app.services.codeagent_mcp_tools import (
    execute_mcp_tool,
    list_mcp_tools,
)
from app.services.codeagent_sandbox import SandboxExecutionContext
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


def test_sandbox_context_is_typed_and_removed_from_public_mcp_payload(monkeypatch) -> None:
    observed: dict[str, object] = {}

    def fake_sandbox(tool_name, payload, context, *, deadline_monotonic=None):
        observed.update(
            tool_name=tool_name,
            payload=payload,
            context=context,
            deadline_monotonic=deadline_monotonic,
        )
        return {"status": "success", "summary": "read"}

    monkeypatch.setattr(codeagent_mcp_tools, "execute_sandbox_tool", fake_sandbox)
    result = execute_mcp_tool(
        "read_file",
        {
            "file_path": "app.py",
            "__codeagent_execution_context": {
                "task_id": "task-1",
                "parent_task_id": None,
                "sandbox_binding_id": "binding-1",
                "tenant_id": "tenant-a",
            },
            "__codeagent_mcp_deadline_monotonic": 12345.0,
        },
    )

    assert result.status == "success"
    assert result.payload == {"file_path": "app.py"}
    assert observed["payload"] == {"file_path": "app.py"}
    assert observed["context"] == SandboxExecutionContext(
        task_id="task-1",
        parent_task_id=None,
        sandbox_binding_id="binding-1",
        tenant_id="tenant-a",
    )
    assert observed["deadline_monotonic"] == 12345.0
    assert "__codeagent_execution_context" not in str(result.result)
    assert "__codeagent_mcp_deadline_monotonic" not in str(result.result)


def test_sandbox_tool_without_trusted_context_fails_closed() -> None:
    result = execute_mcp_tool("read_file", {"file_path": "app.py"})

    assert result.status == "failed"
    assert result.result["error_code"] == "sandbox_context_missing"


def test_search_knowledge_base_wraps_local_only_retrieval(monkeypatch) -> None:
    def fake_retrieve(
        query: str,
        retrieval_scopes: list[str],
        top_k: int = 5,
    ):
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

    monkeypatch.setattr(
        codeagent_mcp_tools,
        "retrieve_local_context_for_scopes",
        fake_retrieve,
    )

    result = execute_mcp_tool("search_knowledge_base", {"query": "422 validation"})

    assert result.tool_name == "search_knowledge_base"
    assert result.status == "success"
    assert result.result["hit_count"] == 1
    assert result.result["hits"][0]["content"] == "422 validation"
    assert "code" in result.result["hits"][0]["scopes"]


@pytest.mark.parametrize(
    ("tool_name", "payload"),
    [
        ("search_knowledge_base", {"query": "architecture guidance"}),
        ("knowledge_search", {"query": "architecture guidance", "top_k": 2}),
        ("coding_standard_search", {"query": "style guidance", "top_k": 2}),
        ("table_schema_search", {"table": "codeagent_tasks"}),
        ("api_doc_search", {"query": "task endpoint", "top_k": 2}),
        ("error_code_query", {"error_code": "404"}),
    ],
)
def test_legacy_knowledge_tools_are_local_only_during_external_rag_outage(
    monkeypatch,
    tool_name: str,
    payload: dict[str, object],
) -> None:
    def unexpected_external_client():
        raise AssertionError(f"{tool_name} must not resolve the external RAG client")

    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", unexpected_external_client)

    result = execute_mcp_tool(tool_name, payload)

    assert result.status == "success"
    definition = next(tool for tool in list_mcp_tools() if tool.name == tool_name)
    assert "local-only" in definition.description


def test_agent_prompt_routes_external_rag_only_through_deepresearch() -> None:
    assert "External RAG may be requested only through deepresearch_retrieval" in (
        codeagent_mcp_tools.AGENT_CORE_SYSTEM_PROMPT
    )
    assert "Start with search_knowledge_base" not in codeagent_mcp_tools.AGENT_CORE_SYSTEM_PROMPT


def test_deepresearch_schema_allows_inferred_scopes_and_rejects_unknown_values() -> None:
    definition = next(
        tool for tool in list_mcp_tools() if tool.name == "deepresearch_retrieval"
    )

    assert definition.input_schema["required"] == ["user_query"]
    assert "retrieval_scopes is optional" in definition.description
    assert "exact declared scopes are preferred" in definition.description
    scope_items = definition.input_schema["properties"]["retrieval_scopes"]["items"]
    assert set(scope_items["enum"]) == {
        "docs",
        "standards",
        "schema",
        "api_docs",
        "code",
        "code_symbols",
        "call_graph",
    }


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


def test_deepresearch_mcp_discloses_fail_closed_outage(monkeypatch) -> None:
    monkeypatch.setattr(
        codeagent_mcp_tools,
        "run_deepresearch_retrieval",
        lambda **kwargs: {
            "rag_status": "unavailable",
            "rag_degradation_reason": "Authorization: Bearer must-not-leak",
            "rag_trace": {},
            "rag_attempted": True,
            "fallback_strategy": "fail_closed",
            "workflow_status": "context_retrieved",
        },
    )

    result = execute_mcp_tool(
        "deepresearch_retrieval",
        {"user_query": "knowledge", "retrieval_scopes": ["docs"]},
    )

    assert result.status == "success"
    assert result.result["fallback_strategy"] == "fail_closed"
    assert "no local knowledge fallback" in result.result["summary"]
    assert "must-not-leak" not in result.result["summary"]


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


def test_grep_prioritizes_source_over_archived_transcripts(monkeypatch, tmp_path):
    source = tmp_path / "app" / "runtime.py"
    archive = tmp_path / "reports" / "historical.py"
    for path in (source, archive):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("class AgentRuntime: pass", encoding="utf-8")
    monkeypatch.setattr(codeagent_mcp_tools, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(type(tmp_path), "rglob", lambda self, pattern: iter((archive, source)))
    monkeypatch.setattr(codeagent_mcp_tools, "MAX_SCAN_FILES", 1)
    result = codeagent_mcp_tools._grep_search_pattern({"pattern": "class AgentRuntime"})
    assert [item["file_path"] for item in result["matches"]] == ["app/runtime.py"]
