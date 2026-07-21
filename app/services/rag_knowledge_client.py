from __future__ import annotations

import json
import math
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.core.network_policy import assert_network_allowed


class RAGKnowledgeError(RuntimeError):
    pass


RAG_PUBLIC_TRACE_FIELDS = (
    "request_id",
    "retrieval_mode",
    "vector_store_provider",
    "query_embedding_dimensions",
    "rerank_provider",
    "rerank_model",
    "rerank_applied",
    "rerank_skip_reason",
    "embedding_latency_ms",
    "vector_search_latency_ms",
    "rerank_latency_ms",
)
RAG_TRACE_FIELDS = (
    *RAG_PUBLIC_TRACE_FIELDS,
    "degradation_reason",
)
RAG_REQUIRED_TRACE_FIELDS = frozenset(RAG_PUBLIC_TRACE_FIELDS)
RAG_TRACE_FIELD_TYPES: dict[str, tuple[type, ...]] = {
    "request_id": (str,),
    "retrieval_mode": (str,),
    "vector_store_provider": (str,),
    "query_embedding_dimensions": (int,),
    "rerank_provider": (str,),
    "rerank_model": (str,),
    "rerank_applied": (bool,),
    "rerank_skip_reason": (str,),
    "embedding_latency_ms": (int, float),
    "vector_search_latency_ms": (int, float),
    "rerank_latency_ms": (int, float),
    "degradation_reason": (str,),
}
RAG_SENSITIVE_TRACE_MARKERS = (
    "authorization",
    "api_key",
    "api-key",
    "api key",
    "bearer ",
    "access_token",
    "prompt",
    "raw_response",
    "raw response body",
    "response_body",
)
RAG_MAX_DIAGNOSTIC_LENGTH = 256
RAG_PUBLIC_STATUSES = frozenset(
    {"not_applicable", "ok", "degraded", "disabled", "bad_response", "unavailable"}
)
RAG_PUBLIC_FALLBACK_STRATEGIES = frozenset({"local_keyword", "fail_closed"})
RAG_ZERO_DIMENSION_MODES = frozenset(
    {"bm25", "answer_override", "exact_error_code"}
)
RAG_NORMAL_NON_VECTOR_MODES = frozenset({"answer_override", "exact_error_code"})


@dataclass(frozen=True)
class RAGNodeSettings:
    enabled: bool = False
    base_url: str = ""
    timeout_seconds: int = 30
    top_k: int = 5
    tenant_id: str = "default"
    permission_tags: tuple[str, ...] = ("public",)
    fail_open: bool = True


@dataclass(frozen=True)
class RAGQueryResult:
    status: str
    hits: list[dict[str, object]]
    degradation_reason: str | None = None
    trace: dict[str, object] = field(default_factory=dict)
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
        except json.JSONDecodeError:
            return RAGQueryResult(
                status="bad_response",
                hits=[],
                degradation_reason="RAG response must be valid JSON.",
            )
        except RAGKnowledgeError as exc:
            return RAGQueryResult(status="unavailable", hits=[], degradation_reason=str(exc))
        try:
            if not isinstance(raw, dict):
                raise RAGKnowledgeError("RAG response must be an object.")
            sources = _extract_sources(raw)
            trace = _extract_trace(raw)
            hits = [_source_to_hit(source, trace) for source in sources]
        except RAGKnowledgeError as exc:
            return RAGQueryResult(
                status="bad_response",
                hits=[],
                degradation_reason=str(exc),
                raw=raw if isinstance(raw, dict) else None,
            )
        status, degradation_reason = _trace_status(trace)
        return RAGQueryResult(
            status=status,
            hits=hits,
            degradation_reason=degradation_reason,
            trace=trace,
            raw=raw,
        )

    def _query_url(self) -> str:
        return f"{self.settings.base_url.rstrip('/')}/query"


def _extract_sources(raw: dict[str, Any]) -> list[dict[str, Any]]:
    sources = raw.get("sources") or raw.get("retrieved_context") or []
    if not isinstance(sources, list):
        raise RAGKnowledgeError("RAG response sources must be a list.")
    return [source for source in sources if isinstance(source, dict)]


def _extract_trace(raw: dict[str, Any]) -> dict[str, object]:
    raw_trace = raw.get("trace")
    if raw_trace is None:
        raw_trace = {}
    if not isinstance(raw_trace, dict):
        raise RAGKnowledgeError("RAG response trace must be an object.")
    for field_name in RAG_PUBLIC_TRACE_FIELDS:
        if field_name not in raw_trace:
            raise RAGKnowledgeError(
                f"RAG response trace is missing required field '{field_name}'."
            )
    trace: dict[str, object] = {}
    for field_name in RAG_TRACE_FIELDS:
        value = raw_trace.get(field_name)
        if (
            field_name in RAG_REQUIRED_TRACE_FIELDS
            and field_name != "rerank_skip_reason"
            and value is None
        ):
            raise RAGKnowledgeError(
                f"RAG response trace field '{field_name}' cannot be null."
            )
        if value is not None and type(value) not in RAG_TRACE_FIELD_TYPES[field_name]:
            raise RAGKnowledgeError(
                f"RAG response trace field '{field_name}' has invalid type."
            )
        if isinstance(value, str):
            value = _sanitize_trace_string(field_name, value)
        trace[field_name] = value
    _validate_trace_invariants(trace)
    return trace


def _validate_trace_invariants(trace: dict[str, object]) -> None:
    for field_name in (
        "request_id",
        "retrieval_mode",
        "vector_store_provider",
        "rerank_provider",
        "rerank_model",
    ):
        if not str(trace.get(field_name) or "").strip():
            raise RAGKnowledgeError(
                f"RAG response trace field '{field_name}' must be a non-empty string."
            )

    retrieval_mode = str(trace.get("retrieval_mode") or "").casefold()
    dimensions = trace.get("query_embedding_dimensions")
    if (
        type(dimensions) is not int
        or dimensions < 0
        or (dimensions == 0 and retrieval_mode not in RAG_ZERO_DIMENSION_MODES)
    ):
        raise RAGKnowledgeError(
            "RAG response trace field 'query_embedding_dimensions' must be positive for vector modes; zero is allowed only for known non-vector modes."
        )
    for field_name in (
        "embedding_latency_ms",
        "vector_search_latency_ms",
        "rerank_latency_ms",
    ):
        value = trace.get(field_name)
        if type(value) not in (int, float) or not math.isfinite(float(value)) or value < 0:
            raise RAGKnowledgeError(
                f"RAG response trace field '{field_name}' must be a finite non-negative number."
            )

    rerank_applied = trace.get("rerank_applied")
    skip_reason = str(trace.get("rerank_skip_reason") or "").strip()
    rerank_provider = str(trace.get("rerank_provider") or "").casefold()
    rerank_model = str(trace.get("rerank_model") or "").casefold()
    if rerank_applied is True and (
        rerank_provider in {"none", "off", "disabled"}
        or rerank_model in {"none", "off", "disabled"}
    ):
        raise RAGKnowledgeError(
            "RAG response trace cannot apply rerank with a disabled provider or model."
        )
    if rerank_applied is True and skip_reason:
        raise RAGKnowledgeError(
            "RAG response trace cannot include rerank_skip_reason when rerank_applied is true."
        )
    if rerank_applied is False and not skip_reason:
        raise RAGKnowledgeError(
            "RAG response trace requires rerank_skip_reason when rerank_applied is false."
        )


def project_public_rag_trace(trace: dict[str, object]) -> dict[str, object]:
    public: dict[str, object] = {}
    for field_name in RAG_PUBLIC_TRACE_FIELDS:
        value = trace.get(field_name)
        if value is None:
            public[field_name] = None
            continue
        if type(value) not in RAG_TRACE_FIELD_TYPES[field_name]:
            continue
        if isinstance(value, str):
            value = _sanitize_trace_string(field_name, value)
        if field_name == "query_embedding_dimensions" and int(value) < 0:
            continue
        if field_name.endswith("_latency_ms") and (
            not math.isfinite(float(value)) or float(value) < 0
        ):
            continue
        public[field_name] = value
    return public


def normalize_public_rag_status(status: object) -> str:
    normalized = str(status or "not_applicable")
    return normalized if normalized in RAG_PUBLIC_STATUSES else "bad_response"


def normalize_public_fallback_strategy(strategy: object) -> str | None:
    normalized = str(strategy or "")
    return normalized if normalized in RAG_PUBLIC_FALLBACK_STRATEGIES else None


def _sanitize_trace_string(field_name: str, value: str) -> str:
    normalized = value.strip()
    folded = normalized.casefold()
    if any(marker in folded for marker in RAG_SENSITIVE_TRACE_MARKERS):
        if field_name == "degradation_reason":
            if "embedding_failed" in folded:
                return "embedding_failed: sensitive details redacted"
            if "rerank_failed" in folded:
                return "rerank_failed: sensitive details redacted"
        return "sensitive trace value redacted"
    return normalized[:RAG_MAX_DIAGNOSTIC_LENGTH]


def _trace_status(trace: dict[str, object]) -> tuple[str, str | None]:
    reason = str(trace.get("degradation_reason") or "").strip() or None
    reason_folded = reason.casefold() if reason else ""
    retrieval_mode = str(trace.get("retrieval_mode") or "").casefold()
    rerank_provider = str(trace.get("rerank_provider") or "").casefold()
    rerank_skip_reason = str(trace.get("rerank_skip_reason") or "").casefold()
    degraded = (
        retrieval_mode == "bm25"
        or (
            retrieval_mode not in RAG_NORMAL_NON_VECTOR_MODES
            and rerank_provider in {"none", "off", "disabled"}
        )
        or rerank_skip_reason == "rerank_failed"
        or "embedding_failed" in reason_folded
        or "rerank_failed" in reason_folded
    )
    return ("degraded", reason or "vector_or_rerank_degraded") if degraded else ("ok", None)


def _metadata(source: dict[str, Any]) -> dict[str, Any]:
    chunk = _chunk(source)
    metadata = source.get("metadata") or chunk.get("metadata") or {}
    return metadata if isinstance(metadata, dict) else {}


def _chunk(source: dict[str, Any]) -> dict[str, Any]:
    chunk = source.get("chunk") or {}
    return chunk if isinstance(chunk, dict) else {}


def _source_to_hit(
    source: dict[str, Any],
    trace: dict[str, object],
) -> dict[str, object]:
    chunk = _chunk(source)
    metadata = _metadata(source)
    source_score = source.get("score")
    source_retrieval_score = source.get("retrieval_score")
    score_value = source_score if source_score is not None else source_retrieval_score
    retrieval_score_value = (
        source_retrieval_score
        if source_retrieval_score is not None
        else source_score
    )
    try:
        score = float(score_value if score_value is not None else 0.0)
        retrieval_score = float(
            retrieval_score_value if retrieval_score_value is not None else 0.0
        )
        rerank_score = (
            float(source["rerank_score"])
            if source.get("rerank_score") is not None
            else None
        )
    except (TypeError, ValueError) as exc:
        raise RAGKnowledgeError("RAG response source scores must be numeric.") from exc
    try:
        line_start = int(source.get("line_start") or 1)
        line_end = int(source.get("line_end") or source.get("line_start") or 1)
    except (TypeError, ValueError) as exc:
        raise RAGKnowledgeError(
            "RAG response source line numbers must be integers."
        ) from exc
    collection = str(
        metadata.get("collection_name")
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
    provider = str(trace.get("vector_store_provider") or "rag")
    return {
        "source_type": "external_rag",
        "path": path,
        "title": str(source.get("title") or metadata.get("title") or path),
        "content": str(source.get("text") or chunk.get("text") or source.get("content") or source.get("chunk_text") or ""),
        "score": score,
        "retrieval_score": retrieval_score,
        "rerank_score": rerank_score,
        "line_start": line_start,
        "line_end": line_end,
        "symbol": None,
        "citation": f"rag:{collection}:{chunk_id}",
        "retrieval_strategy": f"external_rag+{provider}",
        "match_reason": f"external RAG source; tenant={metadata.get('tenant_id', 'unknown')}",
    }
