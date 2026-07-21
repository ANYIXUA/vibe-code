from pathlib import Path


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
