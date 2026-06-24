from app.services.rag_knowledge_client import RAGKnowledgeClient, RAGNodeSettings
from app.core.config import Settings
from app.services.rag_knowledge_client import RAGKnowledgeError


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
                    "text": "SSE progress events reviewer writer evidence",
                    "score": 0.86,
                    "metadata": {
                        "source_path": "kb/runbook.md",
                        "collection_name": "ops_default",
                        "tenant_id": "tenant-a",
                        "permission_tags": ["public"],
                    },
                }
            ],
            "trace": {
                "vector_store_provider": "milvus",
                "collection": "ops_default",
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
    assert result.hits[0]["retrieval_strategy"] == "external_rag+milvus"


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
            "trace": {"retrieval_mode": "hybrid"},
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
