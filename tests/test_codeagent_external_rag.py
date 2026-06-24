from app.services import codeagent_retrieval


class FakeRAGClient:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def query(self, question, *, session_id=None, user_id=None, top_k=None):
        self.calls.append((question, top_k))
        return self.result


def test_retrieve_context_prefers_external_rag_hits_when_enabled(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(
        RAGQueryResult(
            status="ok",
            hits=[
                {
                    "source_type": "external_rag",
                    "path": "kb/runbook.md",
                    "title": "Runbook",
                    "content": "SSE progress events reviewer writer evidence",
                    "score": 0.95,
                    "line_start": 1,
                    "line_end": 1,
                    "symbol": None,
                    "citation": "rag:ops:chunk-1",
                    "retrieval_strategy": "external_rag+milvus",
                    "match_reason": "external RAG source",
                }
            ],
        )
    )
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)
    monkeypatch.setattr(codeagent_retrieval, "_rag_node_enabled", lambda: True)

    hits = codeagent_retrieval.retrieve_context_for_scopes("SSE progress events", ["docs"], top_k=3)

    assert fake_client.calls == [("SSE progress events", 3)]
    assert hits[0]["citation"] == "rag:ops:chunk-1"
    assert hits[0]["source_type"] == "external_rag"


def test_retrieve_context_falls_back_to_local_hits_when_rag_unavailable(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(RAGQueryResult(status="unavailable", hits=[], degradation_reason="timeout"))
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)
    monkeypatch.setattr(codeagent_retrieval, "_rag_node_enabled", lambda: True)

    hits = codeagent_retrieval.retrieve_context_for_scopes(
        "SSE progress events reviewer writer evidence",
        ["docs"],
        top_k=3,
    )

    assert fake_client.calls == [("SSE progress events reviewer writer evidence", 3)]
    assert hits
    assert all(item["source_type"] != "external_rag" for item in hits)


def test_deepresearch_accepts_external_rag_citations(monkeypatch):
    from app.services.deepresearch_retrieval import run_deepresearch_retrieval
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(
        RAGQueryResult(
            status="ok",
            hits=[
                {
                    "source_type": "external_rag",
                    "path": "kb/sse.md",
                    "title": "SSE Evidence",
                    "content": "SSE progress events reviewer writer evidence workflow citations",
                    "score": 0.99,
                    "line_start": 1,
                    "line_end": 1,
                    "symbol": None,
                    "citation": "rag:ops:chunk-sse",
                    "retrieval_strategy": "external_rag+milvus",
                    "match_reason": "external RAG source SSE progress events reviewer writer evidence",
                }
            ],
        )
    )
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)
    monkeypatch.setattr(codeagent_retrieval, "_rag_node_enabled", lambda: True)

    result = run_deepresearch_retrieval(
        user_query="SSE progress events reviewer writer evidence",
        retrieval_scopes=["docs"],
    )

    assert any(item["citation"] == "rag:ops:chunk-sse" for item in result["research_evidence"])


def test_retrieval_strategy_mentions_external_rag_when_configured(monkeypatch):
    from app.api.routes import code_agent

    monkeypatch.setattr(code_agent, "_external_rag_strategy_suffix", lambda: "+external_rag")

    assert code_agent._retrieval_strategy() == "bm25+local_vector+rerank+external_rag"
