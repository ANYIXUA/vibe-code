from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

from app.core.network_policy import assert_network_allowed


class RAGKnowledgeError(RuntimeError):
    pass


@dataclass(frozen=True)
class RAGNodeSettings:
    enabled: bool = False
    base_url: str = ""
    timeout_seconds: int = 5
    top_k: int = 5
    tenant_id: str = "default"
    permission_tags: tuple[str, ...] = ("public",)
    fail_open: bool = True


@dataclass(frozen=True)
class RAGQueryResult:
    status: str
    hits: list[dict[str, object]]
    degradation_reason: str | None = None
    raw: dict[str, Any] | None = None


class RAGTransport(Protocol):
    def post_json(self, url: str, payload: dict[str, object], timeout_seconds: int) -> dict[str, Any]:
        ...


class UrlLibRAGTransport:
    def post_json(self, url: str, payload: dict[str, object], timeout_seconds: int) -> dict[str, Any]:
        assert_network_allowed(url)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
            raise RAGKnowledgeError(str(exc)) from exc


class RAGKnowledgeClient:
    def __init__(self, settings: RAGNodeSettings, transport: RAGTransport | None = None) -> None:
        self.settings = settings
        self.transport = transport or UrlLibRAGTransport()

    def query(
        self,
        question: str,
        *,
        session_id: str | None = None,
        user_id: str | None = None,
        top_k: int | None = None,
    ) -> RAGQueryResult:
        if not self.settings.enabled:
            return RAGQueryResult(status="disabled", hits=[], degradation_reason="rag_node_disabled")
        if not self.settings.base_url.strip():
            return RAGQueryResult(status="unavailable", hits=[], degradation_reason="rag_node_base_url_missing")
        payload = {
            "question": question,
            "top_k": max(1, int(top_k or self.settings.top_k)),
            "session_id": session_id,
            "user_id": user_id,
            "tenant_id": self.settings.tenant_id,
            "permission_tags": list(self.settings.permission_tags),
        }
        try:
            raw = self.transport.post_json(self._query_url(), payload, self.settings.timeout_seconds)
        except RAGKnowledgeError as exc:
            return RAGQueryResult(status="unavailable", hits=[], degradation_reason=str(exc))
        try:
            hits = [_source_to_hit(source, raw) for source in _extract_sources(raw)]
        except RAGKnowledgeError as exc:
            return RAGQueryResult(status="bad_response", hits=[], degradation_reason=str(exc), raw=raw)
        return RAGQueryResult(status="ok", hits=hits, raw=raw)

    def _query_url(self) -> str:
        return f"{self.settings.base_url.rstrip('/')}/query"


def _extract_sources(raw: dict[str, Any]) -> list[dict[str, Any]]:
    sources = raw.get("sources") or raw.get("retrieved_context") or []
    if not isinstance(sources, list):
        raise RAGKnowledgeError("RAG response sources must be a list.")
    return [source for source in sources if isinstance(source, dict)]


def _metadata(source: dict[str, Any]) -> dict[str, Any]:
    chunk = _chunk(source)
    metadata = source.get("metadata") or chunk.get("metadata") or {}
    return metadata if isinstance(metadata, dict) else {}


def _chunk(source: dict[str, Any]) -> dict[str, Any]:
    chunk = source.get("chunk") or {}
    return chunk if isinstance(chunk, dict) else {}


def _source_to_hit(source: dict[str, Any], raw: dict[str, Any]) -> dict[str, object]:
    chunk = _chunk(source)
    metadata = _metadata(source)
    trace = raw.get("trace") if isinstance(raw.get("trace"), dict) else {}
    collection = str(
        metadata.get("collection_name")
        or trace.get("collection")
        or raw.get("collection")
        or "default"
    )
    chunk_id = str(
        source.get("chunk_id")
        or chunk.get("id")
        or source.get("id")
        or source.get("citation")
        or "unknown"
    )
    path = str(
        metadata.get("source_path")
        or source.get("path")
        or source.get("document_id")
        or chunk.get("document_id")
        or chunk_id
    )
    provider = str(trace.get("vector_store_provider") or metadata.get("vector_store_provider") or "rag")
    return {
        "source_type": "external_rag",
        "path": path,
        "title": str(source.get("title") or metadata.get("title") or path),
        "content": str(source.get("text") or chunk.get("text") or source.get("content") or source.get("chunk_text") or ""),
        "score": float(source.get("score") or source.get("retrieval_score") or 0.0),
        "line_start": int(source.get("line_start") or 1),
        "line_end": int(source.get("line_end") or source.get("line_start") or 1),
        "symbol": None,
        "citation": f"rag:{collection}:{chunk_id}",
        "retrieval_strategy": f"external_rag+{provider}",
        "match_reason": f"external RAG source; tenant={metadata.get('tenant_id', 'unknown')}",
    }
