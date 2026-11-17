from pathlib import Path

from app.services import codeagent_retrieval


DOC_PATH = Path(__file__).resolve().parents[1] / "docs" / "codeagent-rag-retrieval.md"


def test_rag_docs_describe_dynamic_agent_gateway_mcp_flow() -> None:
    content = DOC_PATH.read_text(encoding="utf-8")

    assert "dynamic-agent-v1" in content
    assert "AgentRuntime -> ToolPolicyGateway -> MCP server -> deepresearch_retrieval" in content
    assert "外部 RAG 只允许通过 `deepresearch_retrieval`" in content
    for stale_claim in (
        "planner -> executor_react",
        "context_evaluator",
        "PlanStep",
        "0.75",
        "web_search_started",
        "runtime_exploration_started",
    ):
        assert stale_claim not in content


def test_local_docs_search_excludes_archived_material(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(codeagent_retrieval, "REPO_ROOT", tmp_path)
    marker = "indexcleanupmarker"
    for path in ("README.md", "docs/guide.md", "docs/evals/old.md", "docs/superpowers/specs/draft.md"):
        document = tmp_path / path
        document.parent.mkdir(parents=True, exist_ok=True)
        document.write_text(f"# {marker}\n", encoding="utf-8")

    codeagent_retrieval.clear_retrieval_cache()
    try:
        hits = codeagent_retrieval.search_docs(marker)
    finally:
        codeagent_retrieval.clear_retrieval_cache()

    assert {hit["path"] for hit in hits} == {"README.md", "docs/guide.md"}
