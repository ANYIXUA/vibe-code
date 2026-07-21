import pytest

from app.services import deepresearch_retrieval


class RecordingGraph:
    def __init__(self) -> None:
        self.states: list[dict[str, object]] = []

    def invoke(self, state: dict[str, object]) -> dict[str, object]:
        self.states.append(state)
        return state


@pytest.mark.parametrize(
    ("user_query", "intent", "expected_scopes"),
    [
        ("Explain the deployment guidance", None, ["docs"]),
        (
            "Find the AgentRuntime class implementation",
            None,
            ["code", "code_symbols", "call_graph"],
        ),
        ("Which columns are in the users table schema?", None, ["schema"]),
        ("Which coding standards apply?", None, ["standards"]),
        ("Which API endpoint handles /tasks?", None, ["api_docs"]),
        ("inspect this failure", "sql_dba", ["schema"]),
        (
            "Explain the available documentation",
            "doc_qa",
            ["api_docs", "docs"],
        ),
    ],
)
def test_missing_deepresearch_scopes_are_inferred_deterministically(
    monkeypatch,
    user_query: str,
    intent: str | None,
    expected_scopes: list[str],
) -> None:
    graph = RecordingGraph()
    monkeypatch.setattr(
        deepresearch_retrieval,
        "build_deepresearch_retrieval_graph",
        lambda: graph,
    )

    deepresearch_retrieval.run_deepresearch_retrieval(
        user_query=user_query,
        intent=intent,
        retrieval_scopes=[],
    )

    assert graph.states[0]["retrieval_scopes"] == expected_scopes


def test_missing_doc_qa_scopes_keep_external_docs_scope_active(monkeypatch) -> None:
    graph = RecordingGraph()
    monkeypatch.setattr(
        deepresearch_retrieval,
        "build_deepresearch_retrieval_graph",
        lambda: graph,
    )

    deepresearch_retrieval.run_deepresearch_retrieval(
        user_query="Explain the available documentation",
        intent="doc_qa",
        retrieval_scopes=None,
    )

    scopes = graph.states[0]["retrieval_scopes"]
    assert scopes == ["api_docs", "docs"]
    assert set(scopes) & {"docs", "standards", "schema"} == {"docs"}


def test_deepresearch_rejects_unknown_scope_before_graph_execution(monkeypatch) -> None:
    monkeypatch.setattr(
        deepresearch_retrieval,
        "build_deepresearch_retrieval_graph",
        lambda: (_ for _ in ()).throw(AssertionError("graph must not execute")),
    )

    with pytest.raises(ValueError, match="Unsupported retrieval scope: mystery"):
        deepresearch_retrieval.run_deepresearch_retrieval(
            user_query="knowledge",
            retrieval_scopes=["docs", "mystery"],
        )
