import json

import pytest

from app.services.rag_knowledge_client import RAGKnowledgeClient, RAGNodeSettings
from app.core.config import Settings
from app.services.rag_knowledge_client import RAGKnowledgeError


def test_rag_node_settings_default_timeout_covers_live_rerank_latency():
    assert RAGNodeSettings().timeout_seconds == 30


class FakeTransport:
    def __init__(self):
        self.requests = []

    def post_json(self, url, payload, timeout_seconds):
        self.requests.append((url, payload, timeout_seconds))
        return {
            "answer": "RAG answer",
            "request_id": "req-1",
            "sources": [
                {
                    "chunk_id": "chunk-1",
                    "document_id": "doc-1",
                    "title": "External Runbook",
                    "text": "SSE progress events executor evidence",
                    "score": 0.91,
                    "retrieval_score": 0.72,
                    "rerank_score": 0.91,
                    "metadata": {
                        "source_path": "kb/runbook.md",
                        "collection_name": "ops_default",
                        "tenant_id": "tenant-a",
                        "permission_tags": ["public"],
                    },
                }
            ],
            "trace": {
                "request_id": "req-1",
                "retrieval_mode": "hybrid",
                "vector_store_provider": "postgresql",
                "query_embedding_dimensions": 1024,
                "rerank_provider": "cross-encoder",
                "rerank_model": "test-reranker",
                "rerank_applied": True,
                "rerank_skip_reason": None,
                "embedding_latency_ms": 1.2,
                "vector_search_latency_ms": 2.3,
                "rerank_latency_ms": 3.4,
                "degradation_reason": None,
                "collection": "ops_default",
                "augmented_context": "must not leave the RAG client",
                "Authorization": "Bearer must-not-leak",
            },
        }


def test_client_posts_rag_query_and_maps_sources_to_retrieval_hits():
    transport = FakeTransport()
    client = RAGKnowledgeClient(
        RAGNodeSettings(
            enabled=True,
            base_url="http://rag-api:8000",
            timeout_seconds=3,
            top_k=5,
            tenant_id="tenant-a",
            permission_tags=("public",),
            fail_open=True,
        ),
        transport=transport,
    )

    result = client.query("SSE progress events", session_id="task-1", user_id="alice", top_k=3)

    assert transport.requests == [
        (
            "http://rag-api:8000/query",
            {
                "question": "SSE progress events",
                "top_k": 3,
                "session_id": "task-1",
                "user_id": "alice",
                "tenant_id": "tenant-a",
                "permission_tags": ["public"],
            },
            3,
        )
    ]
    assert result.status == "ok"
    assert result.degradation_reason is None
    assert result.hits[0]["source_type"] == "external_rag"
    assert result.hits[0]["path"] == "kb/runbook.md"
    assert result.hits[0]["citation"] == "rag:ops_default:chunk-1"
    assert result.hits[0]["retrieval_strategy"] == "external_rag+postgresql"
    assert result.hits[0]["retrieval_score"] == 0.72
    assert result.hits[0]["rerank_score"] == 0.91
    assert result.trace == {
        "request_id": "req-1",
        "retrieval_mode": "hybrid",
        "vector_store_provider": "postgresql",
        "query_embedding_dimensions": 1024,
        "rerank_provider": "cross-encoder",
        "rerank_model": "test-reranker",
        "rerank_applied": True,
        "rerank_skip_reason": None,
        "embedding_latency_ms": 1.2,
        "vector_search_latency_ms": 2.3,
        "rerank_latency_ms": 3.4,
        "degradation_reason": None,
    }
    assert "augmented_context" not in result.trace
    assert "Authorization" not in result.trace


def test_client_marks_embedding_or_rerank_failure_as_degraded():
    transport = FakeTransport()
    original = transport.post_json

    def degraded(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["rerank_applied"] = False
        raw["trace"]["rerank_skip_reason"] = "rerank_failed"
        raw["trace"]["degradation_reason"] = "rerank_failed: model unavailable"
        return raw

    transport.post_json = degraded
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "degraded"
    assert result.degradation_reason == "rerank_failed: model unavailable"


def test_client_does_not_treat_not_enough_candidates_as_degraded():
    transport = FakeTransport()
    original = transport.post_json

    def skipped(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["rerank_applied"] = False
        raw["trace"]["rerank_skip_reason"] = "not_enough_candidates"
        return raw

    transport.post_json = skipped
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "ok"


@pytest.mark.parametrize(
    ("retrieval_mode", "expected_status"),
    [
        ("bm25", "degraded"),
        ("answer_override", "ok"),
        ("exact_error_code", "ok"),
    ],
)
def test_client_accepts_zero_dimension_non_vector_producer_contract(
    retrieval_mode,
    expected_status,
):
    transport = FakeTransport()
    original = transport.post_json

    def non_vector_response(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"].update(
            {
                "retrieval_mode": retrieval_mode,
                "vector_store_provider": "none",
                "query_embedding_dimensions": 0,
                "rerank_provider": "none",
                "rerank_model": "none",
                "rerank_applied": False,
                "rerank_skip_reason": retrieval_mode,
                "embedding_latency_ms": 0.0,
                "vector_search_latency_ms": 0.0,
                "rerank_latency_ms": 0.0,
                "degradation_reason": None,
            }
        )
        return raw

    transport.post_json = non_vector_response
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == expected_status
    assert result.trace["query_embedding_dimensions"] == 0
    assert result.hits[0]["citation"] == "rag:ops_default:chunk-1"


@pytest.mark.parametrize("retrieval_mode", ["vector", "hybrid"])
def test_client_rejects_zero_dimensions_for_vector_modes(retrieval_mode):
    transport = FakeTransport()
    original = transport.post_json

    def invalid_vector_response(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["retrieval_mode"] = retrieval_mode
        raw["trace"]["query_embedding_dimensions"] = 0
        return raw

    transport.post_json = invalid_vector_response
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []


def test_public_trace_projection_preserves_explicit_zero_dimensions():
    from app.services.rag_knowledge_client import project_public_rag_trace

    trace = FakeTransport().post_json("", {}, 0)["trace"]
    trace["retrieval_mode"] = "exact_error_code"
    trace["query_embedding_dimensions"] = 0

    public = project_public_rag_trace(trace)

    assert public["query_embedding_dimensions"] == 0


class FailingTransport:
    def post_json(self, url, payload, timeout_seconds):
        raise RAGKnowledgeError("connection refused")


def test_settings_exposes_rag_node_options():
    settings = Settings(
        rag_node_enabled=True,
        rag_node_base_url="http://rag-api:8000",
        rag_node_timeout_seconds=7,
        rag_node_top_k=4,
        rag_node_tenant_id="tenant-a",
        rag_node_permission_tags="public,OPS_L2",
        rag_node_fail_open=False,
    )

    assert settings.rag_node_permission_tag_list == ("public", "OPS_L2")


def test_client_classifies_transport_failure_as_unavailable():
    client = RAGKnowledgeClient(
        RAGNodeSettings(
            enabled=True,
            base_url="http://rag-api:8000",
            timeout_seconds=3,
            top_k=5,
            tenant_id="tenant-a",
            permission_tags=("public",),
            fail_open=True,
        ),
        transport=FailingTransport(),
    )

    result = client.query("SSE")

    assert result.status == "unavailable"
    assert result.hits == []
    assert result.degradation_reason == "connection refused"


class NestedChunkTransport:
    def post_json(self, url, payload, timeout_seconds):
        return {
            "answer": "RAG answer",
            "sources": [
                {
                    "chunk": {
                        "id": "chunk-nested",
                        "document_id": "doc-nested",
                        "text": "Nested chunk text for SSE evidence",
                        "metadata": {
                            "source_path": "kb/nested.md",
                            "collection_name": "ops_nested",
                            "title": "Nested Source",
                            "tenant_id": "tenant-a",
                        },
                    },
                    "score": 0.77,
                    "retrieval_score": 0.77,
                }
            ],
            "trace": {
                "request_id": "req-nested",
                "retrieval_mode": "hybrid",
                "vector_store_provider": "postgresql",
                "query_embedding_dimensions": 1024,
                "rerank_provider": "cross-encoder",
                "rerank_model": "test-reranker",
                "rerank_applied": False,
                "rerank_skip_reason": "not_enough_candidates",
                "embedding_latency_ms": 1.0,
                "vector_search_latency_ms": 2.0,
                "rerank_latency_ms": 0.0,
            },
        }


def test_client_maps_rag_retrieval_result_chunk_shape():
    client = RAGKnowledgeClient(
        RAGNodeSettings(
            enabled=True,
            base_url="http://rag-api:8000",
            timeout_seconds=3,
            top_k=5,
            tenant_id="tenant-a",
            permission_tags=("public",),
            fail_open=True,
        ),
        transport=NestedChunkTransport(),
    )

    result = client.query("SSE")

    assert result.hits[0]["path"] == "kb/nested.md"
    assert result.hits[0]["title"] == "Nested Source"
    assert result.hits[0]["content"] == "Nested chunk text for SSE evidence"
    assert result.hits[0]["citation"] == "rag:ops_nested:chunk-nested"


class BadResponseTransport:
    def post_json(self, url, payload, timeout_seconds):
        return {"sources": {"not": "a list"}}


def test_client_classifies_bad_response_shape():
    client = RAGKnowledgeClient(
        RAGNodeSettings(
            enabled=True,
            base_url="http://rag-api:8000",
            timeout_seconds=3,
            top_k=5,
            tenant_id="tenant-a",
            permission_tags=("public",),
            fail_open=True,
        ),
        transport=BadResponseTransport(),
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []
    assert result.degradation_reason == "RAG response sources must be a list."


class BadTraceTransport:
    def post_json(self, url, payload, timeout_seconds):
        return {"sources": [], "trace": "raw trace must not pass through"}


def test_client_classifies_non_object_trace_as_bad_response():
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=BadTraceTransport(),
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []
    assert result.trace == {}
    assert result.degradation_reason == "RAG response trace must be an object."


def test_client_classifies_partial_trace_as_bad_response():
    transport = FakeTransport()
    original = transport.post_json

    def partial_trace(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"] = {"retrieval_mode": "hybrid"}
        return raw

    transport.post_json = partial_trace
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []
    assert "missing required field" in str(result.degradation_reason)


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("request_id", ""),
        ("query_embedding_dimensions", 0),
        ("rerank_applied", None),
        ("embedding_latency_ms", -1),
        ("vector_search_latency_ms", float("nan")),
    ],
)
def test_client_classifies_invalid_required_trace_values_as_bad_response(
    field_name,
    invalid_value,
):
    transport = FakeTransport()
    original = transport.post_json

    def invalid_trace(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"][field_name] = invalid_value
        return raw

    transport.post_json = invalid_trace
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []


@pytest.mark.parametrize(
    ("rerank_applied", "rerank_skip_reason"),
    [
        (True, "rerank_failed"),
        (False, None),
    ],
)
def test_client_classifies_contradictory_rerank_trace_as_bad_response(
    rerank_applied,
    rerank_skip_reason,
):
    transport = FakeTransport()
    original = transport.post_json

    def contradictory_trace(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["rerank_applied"] = rerank_applied
        raw["trace"]["rerank_skip_reason"] = rerank_skip_reason
        return raw

    transport.post_json = contradictory_trace
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []


def test_client_rejects_applied_rerank_with_disabled_provider():
    transport = FakeTransport()
    original = transport.post_json

    def contradictory_provider(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["rerank_provider"] = "disabled"
        return raw

    transport.post_json = contradictory_provider
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []


def test_client_classifies_malformed_rerank_score_as_bad_response():
    transport = FakeTransport()
    original = transport.post_json

    def malformed_score(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["sources"][0]["rerank_score"] = "not-a-number"
        return raw

    transport.post_json = malformed_score
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []
    assert result.degradation_reason == "RAG response source scores must be numeric."


def test_client_rejects_container_values_in_allowlisted_trace_fields():
    transport = FakeTransport()
    original = transport.post_json

    def nested_sensitive_value(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["degradation_reason"] = {
            "Authorization": "Bearer must-not-leak",
            "prompt": "must-not-leak",
        }
        return raw

    transport.post_json = nested_sensitive_value
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.trace == {}
    assert result.degradation_reason == "RAG response trace field 'degradation_reason' has invalid type."


def test_client_redacts_sensitive_degradation_reason_details():
    transport = FakeTransport()
    original = transport.post_json

    def sensitive_reason(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["rerank_applied"] = False
        raw["trace"]["rerank_skip_reason"] = "rerank_failed"
        raw["trace"]["degradation_reason"] = (
            "rerank_failed: Authorization: Bearer must-not-leak; prompt=must-not-leak"
        )
        return raw

    transport.post_json = sensitive_reason
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "degraded"
    assert result.degradation_reason == "rerank_failed: sensitive details redacted"
    assert result.trace["degradation_reason"] == "rerank_failed: sensitive details redacted"


def test_client_truncates_long_degradation_reason_details():
    transport = FakeTransport()
    original = transport.post_json

    def long_reason(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["rerank_applied"] = False
        raw["trace"]["rerank_skip_reason"] = "rerank_failed"
        raw["trace"]["degradation_reason"] = "rerank_failed: " + ("x" * 400)
        return raw

    transport.post_json = long_reason
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "degraded"
    assert len(result.degradation_reason) == 256
    assert result.trace["degradation_reason"] == result.degradation_reason


@pytest.mark.parametrize(
    ("field_name", "unsafe_value"),
    [
        ("request_id", "Authorization: Bearer must-not-leak"),
        ("rerank_model", "prompt contents: must-not-leak"),
        ("degradation_reason", "api key: must-not-leak"),
        ("degradation_reason", "raw response body: must-not-leak"),
    ],
)
def test_client_redacts_sensitive_values_from_every_string_trace_field(field_name, unsafe_value):
    transport = FakeTransport()
    original = transport.post_json

    def sensitive_trace_value(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"][field_name] = unsafe_value
        return raw

    transport.post_json = sensitive_trace_value
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "ok"
    assert result.trace[field_name] == "sensitive trace value redacted"
    assert "must-not-leak" not in repr(result.trace)


class NonObjectResponseTransport:
    def post_json(self, url, payload, timeout_seconds):
        return ["not", "an", "object"]


def test_client_classifies_non_object_top_level_response_as_bad_response():
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=NonObjectResponseTransport(),
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []
    assert result.trace == {}
    assert result.raw is None
    assert result.degradation_reason == "RAG response must be an object."


@pytest.mark.parametrize(
    ("field_name", "malformed_value"),
    [("line_start", "not-an-integer"), ("line_end", {"not": "an integer"})],
)
def test_client_classifies_malformed_source_line_numbers_as_bad_response(field_name, malformed_value):
    transport = FakeTransport()
    original = transport.post_json

    def malformed_line(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["sources"][0][field_name] = malformed_value
        return raw

    transport.post_json = malformed_line
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []
    assert result.degradation_reason == "RAG response source line numbers must be integers."


def test_client_preserves_explicit_zero_retrieval_score():
    transport = FakeTransport()
    original = transport.post_json

    def zero_retrieval_score(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["sources"][0]["score"] = 0.91
        raw["sources"][0]["retrieval_score"] = 0.0
        return raw

    transport.post_json = zero_retrieval_score
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "ok"
    assert result.hits[0]["score"] == 0.91
    assert result.hits[0]["retrieval_score"] == 0.0


def test_client_classifies_embedding_failure_reason_case_insensitively():
    transport = FakeTransport()
    original = transport.post_json

    def mixed_case_failure(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["degradation_reason"] = "Embedding_Failed: model unavailable"
        return raw

    transport.post_json = mixed_case_failure
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "degraded"
    assert result.degradation_reason == "Embedding_Failed: model unavailable"


class InvalidJSONTransport:
    def post_json(self, url, payload, timeout_seconds):
        raise json.JSONDecodeError("Expecting value", "not-json", 0)


def test_client_classifies_invalid_json_response_as_bad_response():
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=InvalidJSONTransport(),
    )

    result = client.query("SSE")

    assert result.status == "bad_response"
    assert result.hits == []
    assert result.trace == {}
    assert result.raw is None
    assert result.degradation_reason == "RAG response must be valid JSON."


def test_client_uses_sanitized_trace_provider_in_public_hit_strategy():
    transport = FakeTransport()
    original = transport.post_json

    def sensitive_provider(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["vector_store_provider"] = (
            "Authorization: Bearer provider-must-not-leak"
        )
        return raw

    transport.post_json = sensitive_provider
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "ok"
    assert result.trace["vector_store_provider"] == "sensitive trace value redacted"
    assert result.hits[0]["retrieval_strategy"] == "external_rag+sensitive trace value redacted"
    assert "provider-must-not-leak" not in repr(result.hits)


def test_client_never_uses_unallowlisted_raw_trace_fields_in_public_hits():
    transport = FakeTransport()
    original = transport.post_json

    def raw_trace_bypass(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["sources"][0]["metadata"].pop("collection_name")
        raw["trace"]["collection"] = "raw-trace-collection-must-not-leak"
        raw["trace"]["prompt"] = "raw-trace-prompt-must-not-leak"
        raw["collection"] = "raw-top-level-collection-must-not-leak"
        return raw

    transport.post_json = raw_trace_bypass
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "ok"
    assert result.hits[0]["citation"] == "rag:default:chunk-1"
    assert "raw-trace" not in repr(result.hits)
    assert "raw-top-level" not in repr(result.hits)
