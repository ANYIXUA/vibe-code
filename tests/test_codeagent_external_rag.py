from types import SimpleNamespace

import pytest

from app.services import codeagent_retrieval


class FakeRAGClient:
    def __init__(self, result, *, fail_open=True):
        self.result = result
        self.calls = []
        self.settings = SimpleNamespace(fail_open=fail_open)

    def query(self, question, *, session_id=None, user_id=None, top_k=None):
        self.calls.append((question, top_k))
        return self.result


def _local_only_batch(batch):
    def retrieve(query, scopes, top_k, *, allow_external_rag):
        assert allow_external_rag is False
        return batch

    return retrieve


def _hit(source_type, citation, score):
    return {
        "source_type": source_type,
        "path": f"{source_type}/{citation}.md",
        "title": citation,
        "content": citation,
        "score": score,
        "line_start": 1,
        "line_end": 1,
        "symbol": None,
        "citation": citation,
        "retrieval_strategy": "external_rag+postgresql" if source_type == "external_rag" else "local_keyword",
        "match_reason": "test fixture",
    }


def test_code_only_scope_never_calls_external_rag(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(RAGQueryResult(status="ok", hits=[]))
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "AgentRuntime class",
        ["code", "code_symbols"],
        top_k=3,
    )

    assert fake_client.calls == []
    assert batch.rag_status == "not_applicable"
    assert batch.hits


def test_disabled_rag_falls_back_for_knowledge_scope(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(
        RAGQueryResult(status="disabled", hits=[], degradation_reason="rag_node_disabled")
    )
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "SSE progress events",
        ["docs"],
        top_k=3,
    )

    assert fake_client.calls == [("SSE progress events", 3)]
    assert batch.rag_status == "disabled"
    assert batch.fallback_strategy == "local_keyword"
    assert batch.hits


def test_mixed_scopes_reserve_slots_for_both_domains(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    rag_hits = [
        {
            "source_type": "external_rag",
            "path": f"kb/{index}.md",
            "title": f"RAG {index}",
            "content": "knowledge",
            "score": 1.0 - index / 10,
            "line_start": 1,
            "line_end": 1,
            "symbol": None,
            "citation": f"rag:default:{index}",
            "retrieval_strategy": "external_rag+postgresql",
            "match_reason": "external RAG source",
        }
        for index in range(4)
    ]
    fake_client = FakeRAGClient(RAGQueryResult(status="ok", hits=rag_hits))
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "AgentRuntime retrieval documentation",
        ["docs", "code"],
        top_k=4,
    )

    assert len(batch.hits) == 4
    assert len([hit for hit in batch.hits if hit["source_type"] == "external_rag"]) == 2
    assert len([hit for hit in batch.hits if hit["source_type"] != "external_rag"]) == 2


def test_mixed_scopes_use_odd_quota_and_fill_unused_slots_deterministically(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    rag_hits = [_hit("external_rag", f"rag-{index}", 1.0 - index / 10) for index in range(3)]
    local_hits = [_hit("code_repo", f"local-{index}", 0.9 - index / 10) for index in range(4)]
    fake_client = FakeRAGClient(RAGQueryResult(status="ok", hits=rag_hits))
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)
    monkeypatch.setattr(codeagent_retrieval, "search_code", lambda query, top_k: local_hits)

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "runtime architecture",
        ["docs", "code"],
        top_k=5,
    )

    assert [hit["citation"] for hit in batch.hits] == [
        "rag-0",
        "rag-1",
        "rag-2",
        "local-0",
        "local-1",
    ]

    one_rag_client = FakeRAGClient(RAGQueryResult(status="ok", hits=rag_hits[:1]))
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: one_rag_client)
    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "runtime architecture",
        ["docs", "code"],
        top_k=4,
    )

    assert [hit["citation"] for hit in batch.hits] == [
        "rag-0",
        "local-0",
        "local-1",
        "local-2",
    ]


def test_degraded_rag_keeps_usable_hits_without_local_doc_fallback(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(
        RAGQueryResult(
            status="degraded",
            hits=[_hit("external_rag", "rag-degraded", 0.8)],
            degradation_reason="rerank_failed",
            trace={"retrieval_mode": "bm25", "rerank_applied": False},
        )
    )
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)
    monkeypatch.setattr(
        codeagent_retrieval,
        "search_docs",
        lambda query, top_k: (_ for _ in ()).throw(AssertionError("unexpected local docs fallback")),
    )

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "architecture guidance",
        ["docs"],
        top_k=3,
    )

    assert [hit["citation"] for hit in batch.hits] == ["rag-degraded"]
    assert batch.rag_status == "degraded"
    assert batch.rag_degradation_reason == "rerank_failed"
    assert batch.rag_trace == {"retrieval_mode": "bm25", "rerank_applied": False}
    assert batch.fallback_strategy is None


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
                    "content": "SSE progress events executor evidence",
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

    hits = codeagent_retrieval.retrieve_context_for_scopes("SSE progress events", ["docs"], top_k=3)

    assert fake_client.calls == [("SSE progress events", 3)]
    assert hits[0]["citation"] == "rag:ops:chunk-1"
    assert hits[0]["source_type"] == "external_rag"


def test_retrieve_context_falls_back_to_local_hits_when_rag_unavailable(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(RAGQueryResult(status="unavailable", hits=[], degradation_reason="timeout"))
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "SSE progress events executor evidence",
        ["docs"],
        top_k=3,
    )

    assert fake_client.calls == [("SSE progress events executor evidence", 3)]
    assert batch.rag_status == "unavailable"
    assert batch.rag_degradation_reason == "timeout"
    assert batch.fallback_strategy == "local_keyword"
    assert batch.hits
    assert all(item["source_type"] != "external_rag" for item in batch.hits)


@pytest.mark.parametrize("status", ["unavailable", "disabled", "bad_response"])
@pytest.mark.parametrize(
    ("fail_open", "expected_strategy", "expected_citations"),
    [
        (True, "local_keyword", ["local-doc"]),
        (False, "fail_closed", []),
    ],
)
def test_rag_outage_honors_fail_open_setting(
    monkeypatch,
    status: str,
    fail_open: bool,
    expected_strategy: str,
    expected_citations: list[str],
):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(
        RAGQueryResult(status=status, hits=[], degradation_reason="upstream outage"),
        fail_open=fail_open,
    )
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)
    monkeypatch.setattr(
        codeagent_retrieval,
        "search_docs",
        lambda query, top_k: [_hit("knowledge_doc", "local-doc", 0.9)],
    )

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "architecture guidance",
        ["docs"],
        top_k=3,
    )

    assert batch.rag_status == status
    assert batch.rag_degradation_reason == "upstream outage"
    assert batch.fallback_strategy == expected_strategy
    assert [item["citation"] for item in batch.hits] == expected_citations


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
                    "content": "SSE progress events executor evidence workflow citations",
                    "score": 0.99,
                    "line_start": 1,
                    "line_end": 1,
                    "symbol": None,
                    "citation": "rag:ops:chunk-sse",
                    "retrieval_strategy": "external_rag+milvus",
                    "match_reason": "external RAG source SSE progress events executor evidence",
                }
            ],
        )
    )
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)

    result = run_deepresearch_retrieval(
        user_query="SSE progress events executor evidence",
        retrieval_scopes=["docs"],
    )

    assert any(item["citation"] == "rag:ops:chunk-sse" for item in result["research_evidence"])


def test_deepresearch_propagates_rag_outage_and_does_not_retry(monkeypatch):
    from app.services import deepresearch_retrieval
    from app.services.codeagent_retrieval import RetrievalBatch

    calls = []

    def fake_batch(query, retrieval_scopes, top_k=5, *, allow_external_rag=True):
        calls.append(allow_external_rag)
        return RetrievalBatch(
            hits=[],
            rag_status="unavailable" if allow_external_rag else "not_applicable",
            rag_degradation_reason="timeout" if allow_external_rag else None,
            fallback_strategy="local_keyword" if allow_external_rag else None,
        )

    monkeypatch.setattr(
        deepresearch_retrieval,
        "retrieve_context_batch_for_scopes",
        fake_batch,
    )

    result = deepresearch_retrieval.run_deepresearch_retrieval(
        user_query="missing knowledge evidence",
        retrieval_scopes=["docs"],
    )

    assert calls[0] is True
    assert all(value is False for value in calls[1:])
    assert result["rag_status"] == "unavailable"
    assert result["rag_degradation_reason"] == "timeout"
    assert result["fallback_strategy"] == "local_keyword"


def test_deepresearch_conflict_round_outage_stops_later_rag_attempts(monkeypatch):
    from app.services import deepresearch_retrieval
    from app.services.codeagent_retrieval import RetrievalBatch

    calls = []
    conflict_hit = {
        "source_type": "external_rag",
        "path": "kb/conflict.md",
        "title": "service outage evidence",
        "content": "conflict: service outage evidence architecture workflow citation",
        "score": 0.99,
        "line_start": 1,
        "line_end": 1,
        "symbol": None,
        "citation": "rag:ops:conflict",
        "retrieval_strategy": "external_rag+milvus",
        "match_reason": "service outage evidence",
    }

    def fake_batch(query, retrieval_scopes, top_k=5, *, allow_external_rag=True):
        calls.append(allow_external_rag)
        if len(calls) == 1:
            return RetrievalBatch(hits=[conflict_hit], rag_status="ok")
        if len(calls) == 2:
            return RetrievalBatch(
                hits=[],
                rag_status="unavailable",
                rag_degradation_reason="timeout",
                rag_trace={"request_id": "outage-round"},
                fallback_strategy="local_keyword",
            )
        return RetrievalBatch(
            hits=[],
            rag_status="not_applicable",
            fallback_strategy="local_keyword",
        )

    monkeypatch.setattr(
        deepresearch_retrieval,
        "retrieve_context_batch_for_scopes",
        fake_batch,
    )

    result = deepresearch_retrieval.run_deepresearch_retrieval(
        user_query="service outage evidence",
        retrieval_scopes=["docs"],
    )

    assert calls[:2] == [True, True]
    assert calls[2:]
    assert all(value is False for value in calls[2:])
    assert result["rag_status"] == "unavailable"
    assert result["rag_degradation_reason"] == "timeout"
    assert result["rag_trace"] == {"request_id": "outage-round"}


def test_deepresearch_retains_degraded_bundle_when_later_rounds_are_ok(monkeypatch):
    from app.services import deepresearch_retrieval
    from app.services.codeagent_retrieval import RetrievalBatch

    calls = []

    def fake_batch(query, retrieval_scopes, top_k=5, *, allow_external_rag=True):
        calls.append(allow_external_rag)
        if len(calls) == 1:
            return RetrievalBatch(
                hits=[],
                rag_status="degraded",
                rag_degradation_reason="rerank_failed",
                rag_trace={"retrieval_mode": "bm25", "rerank_applied": False},
            )
        return RetrievalBatch(
            hits=[],
            rag_status="ok",
            rag_trace={"retrieval_mode": "hybrid", "rerank_applied": True},
        )

    monkeypatch.setattr(
        deepresearch_retrieval,
        "retrieve_context_batch_for_scopes",
        fake_batch,
    )

    result = deepresearch_retrieval.run_deepresearch_retrieval(
        user_query="degraded knowledge evidence",
        retrieval_scopes=["docs"],
    )

    assert len(calls) == 3
    assert all(calls)
    assert result["rag_status"] == "degraded"
    assert result["rag_degradation_reason"] == "rerank_failed"
    assert result["rag_trace"] == {"retrieval_mode": "bm25", "rerank_applied": False}
    assert result["rag_attempted"] is True


def test_deepresearch_retains_outage_bundle_over_later_healthier_rounds(monkeypatch):
    from app.services import deepresearch_retrieval
    from app.services.codeagent_retrieval import RetrievalBatch

    batches = iter(
        [
            RetrievalBatch(
                hits=[],
                rag_status="unavailable",
                rag_degradation_reason="timeout",
                rag_trace={"request_id": "outage"},
                fallback_strategy="fail_closed",
            ),
            RetrievalBatch(
                hits=[],
                rag_status="degraded",
                rag_degradation_reason="rerank_failed",
                rag_trace={"request_id": "degraded"},
            ),
            RetrievalBatch(
                hits=[],
                rag_status="ok",
                rag_trace={"request_id": "ok"},
            ),
        ]
    )
    monkeypatch.setattr(
        deepresearch_retrieval,
        "retrieve_context_batch_for_scopes",
        lambda *args, **kwargs: next(batches),
    )

    result = deepresearch_retrieval.run_deepresearch_retrieval(
        user_query="outage evidence",
        retrieval_scopes=["docs"],
    )

    assert result["rag_status"] == "unavailable"
    assert result["rag_degradation_reason"] == "timeout"
    assert result["rag_trace"] == {"request_id": "outage"}
    assert result["fallback_strategy"] == "fail_closed"


def test_deepresearch_equal_severity_uses_new_evidence_without_erasing_bundle(monkeypatch):
    from app.services import deepresearch_retrieval
    from app.services.codeagent_retrieval import RetrievalBatch

    batches = iter(
        [
            RetrievalBatch(
                hits=[],
                rag_status="degraded",
                rag_degradation_reason="embedding_failed",
                rag_trace={"request_id": "old"},
                fallback_strategy="local_keyword",
            ),
            RetrievalBatch(
                hits=[],
                rag_status="degraded",
                rag_trace={"request_id": "new"},
            ),
            RetrievalBatch(hits=[], rag_status="degraded"),
        ]
    )
    monkeypatch.setattr(
        deepresearch_retrieval,
        "retrieve_context_batch_for_scopes",
        lambda *args, **kwargs: next(batches),
    )

    result = deepresearch_retrieval.run_deepresearch_retrieval(
        user_query="degraded evidence",
        retrieval_scopes=["docs"],
    )

    assert result["rag_status"] == "degraded"
    assert result["rag_degradation_reason"] == "embedding_failed"
    assert result["rag_trace"] == {"request_id": "new"}
    assert result["fallback_strategy"] == "local_keyword"


def test_deepresearch_equal_severity_empty_rounds_do_not_replace_outage_status(monkeypatch):
    from app.services import deepresearch_retrieval
    from app.services.codeagent_retrieval import RetrievalBatch

    batches = iter(
        [
            RetrievalBatch(
                hits=[],
                rag_status="unavailable",
                rag_degradation_reason="timeout",
                rag_trace={"request_id": "outage"},
                fallback_strategy="local_keyword",
            ),
            RetrievalBatch(hits=[], rag_status="bad_response"),
            RetrievalBatch(hits=[], rag_status="disabled"),
        ]
    )
    monkeypatch.setattr(
        deepresearch_retrieval,
        "retrieve_context_batch_for_scopes",
        lambda *args, **kwargs: next(batches),
    )

    result = deepresearch_retrieval.run_deepresearch_retrieval(
        user_query="outage evidence",
        retrieval_scopes=["docs"],
    )

    assert result["rag_status"] == "unavailable"
    assert result["rag_degradation_reason"] == "timeout"
    assert result["rag_trace"] == {"request_id": "outage"}
    assert result["fallback_strategy"] == "local_keyword"


def test_retrieval_strategy_mentions_external_rag_when_configured(monkeypatch):
    from app.api.routes import code_agent

    monkeypatch.setattr(code_agent, "_external_rag_strategy_suffix", lambda: "+external_rag")

    assert code_agent._retrieval_strategy() == "local_keyword+external_rag"


def test_retrieval_context_api_never_calls_external_rag(monkeypatch):
    from app.api.routes import code_agent
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(RAGQueryResult(status="ok", hits=[]))
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)
    monkeypatch.setattr(code_agent, "_external_rag_strategy_suffix", lambda: "+external_rag")

    result = code_agent.retrieve_codeagent_context(
        code_agent.RetrievalSearchRequest(query="SSE documentation", top_k=3),
        current_user={"username": "alice"},
    )

    assert fake_client.calls == []
    assert result["retrieval_strategy"] == "local_keyword"
    assert result["rag_status"] == "not_applicable"
    assert all(hit.get("source_type") != "external_rag" for hit in result["hits"])


def test_retrieval_context_api_returns_safe_rag_trace(monkeypatch):
    from app.api.routes import code_agent

    batch = codeagent_retrieval.RetrievalBatch(
        hits=[],
        rag_status="ok",
        rag_degradation_reason="prompt copied-secret-must-not-leak",
        rag_trace={
            "request_id": "req-1",
            "retrieval_mode": "hybrid",
            "vector_store_provider": "postgresql",
            "query_embedding_dimensions": 1024,
            "rerank_provider": "cross-encoder",
            "rerank_model": "test-reranker",
            "rerank_applied": True,
            "rerank_skip_reason": None,
            "embedding_latency_ms": 1.0,
            "vector_search_latency_ms": 2.0,
            "rerank_latency_ms": 3.0,
            "degradation_reason": "Authorization: Bearer must-not-leak",
            "internal_reason": "api key copied-secret-must-not-leak",
        },
    )
    monkeypatch.setattr(
        code_agent,
        "retrieve_context_batch_for_scopes",
        _local_only_batch(batch),
    )

    result = code_agent.retrieve_codeagent_context(
        code_agent.RetrievalSearchRequest(query="SSE documentation", top_k=3),
        current_user={"username": "alice"},
    )

    assert result["rag_status"] == "ok"
    assert result["rag_trace"]["rerank_applied"] is True
    assert "rag_degradation_reason" not in result
    assert "degradation_reason" not in result["rag_trace"]
    serialized = repr(result)
    assert "must-not-leak" not in serialized
    assert "internal_reason" not in serialized
    assert "raw" not in result


def test_retrieval_context_api_normalizes_unsafe_status_and_trace_values(monkeypatch):
    from app.api.routes import code_agent

    batch = codeagent_retrieval.RetrievalBatch(
        hits=[],
        rag_status="ok\nAuthorization: Bearer status-must-not-leak",
        rag_degradation_reason="copied-secret-must-not-leak",
        rag_trace={
            "request_id": "prompt: copied-secret-must-not-leak",
            "retrieval_mode": "hybrid",
            "vector_store_provider": "Authorization: Bearer provider-must-not-leak",
            "query_embedding_dimensions": 1024,
            "rerank_provider": "cross-encoder",
            "rerank_model": "api key: model-must-not-leak",
            "rerank_applied": True,
            "rerank_skip_reason": None,
            "embedding_latency_ms": 1.0,
            "vector_search_latency_ms": 2.0,
            "rerank_latency_ms": 3.0,
            "degradation_reason": "copied-secret-must-not-leak",
        },
        fallback_strategy="local_keyword",
    )
    monkeypatch.setattr(
        code_agent,
        "retrieve_context_batch_for_scopes",
        _local_only_batch(batch),
    )

    result = code_agent.retrieve_codeagent_context(
        code_agent.RetrievalSearchRequest(query="SSE documentation", top_k=3),
        current_user={"username": "alice"},
    )

    assert result["rag_status"] == "bad_response"
    assert result["fallback_strategy"] == "local_keyword"
    assert "must-not-leak" not in repr(result)
