from __future__ import annotations

from functools import lru_cache
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from app.services.codeagent_retrieval import RetrievalBatch, retrieve_context_batch_for_scopes


MIN_EVIDENCE_COUNT = 3
MIN_CITATION_COUNT = 2
MIN_AVERAGE_CONFIDENCE = 0.55
MIN_SUPPORT_CONFIDENCE = 0.45
MAX_RESEARCH_ROUNDS = 3
RAG_OUTAGE_STATUSES = {"unavailable", "disabled", "bad_response"}
RAG_STATUS_SEVERITY = {
    "not_applicable": 0,
    "ok": 1,
    "degraded": 2,
    "disabled": 3,
    "bad_response": 3,
    "unavailable": 3,
}
ALLOWED_RETRIEVAL_SCOPES = frozenset(
    {"docs", "standards", "schema", "api_docs", "code", "code_symbols", "call_graph"}
)
INFERRED_SCOPE_ORDER = (
    "code",
    "code_symbols",
    "call_graph",
    "schema",
    "standards",
    "api_docs",
    "docs",
)
SCOPE_CUES = {
    "code": (
        "source code",
        "implementation",
        "function",
        "class",
        "stack trace",
        "traceback",
        "源码",
        "代码",
        "函数",
        "类",
        "调用链",
    ),
    "schema": ("schema", "table", "column", "database", "sql", "表结构", "数据库", "字段"),
    "standards": ("coding standard", "coding standards", "style guide", "convention", "编码规范", "代码规范"),
    "api_docs": ("api", "endpoint", "swagger", "openapi", "接口", "路由"),
}
INTENT_SCOPE_GROUPS = {
    "incident_data_query": ("schema",),
    "data_query": ("schema",),
    "sql_dba": ("schema",),
    "code_debug": ("code",),
    "code_explain": ("code",),
    "code_generation": ("code", "standards"),
    "code_review": ("code", "standards"),
    "doc_qa": ("api_docs", "docs"),
}


class DeepResearchState(TypedDict, total=False):
    user_query: str
    intent: str
    normalized_query: str
    retrieval_scopes: list[str]
    task_plan: list[str]
    round_queries: list[str]
    current_query: str
    current_round: int
    max_rounds: int
    retrieved_context: list[dict[str, object]]
    research_evidence: list[dict[str, object]]
    research_rounds: int
    evidence_score: float
    gaps: list[str]
    conflicts: list[dict[str, object]]
    retrieval_quality: dict[str, object]
    conflict_checked: bool
    next_action: str
    workflow_status: str
    rag_status: str
    rag_degradation_reason: str | None
    rag_trace: dict[str, object]
    rag_attempted: bool
    fallback_strategy: str | None


def _merge_rag_state(state: DeepResearchState, batch: RetrievalBatch) -> dict[str, object]:
    current = str(state.get("rag_status") or "not_applicable")
    current_severity = RAG_STATUS_SEVERITY.get(current, 0)
    batch_severity = RAG_STATUS_SEVERITY.get(batch.rag_status, 0)
    if batch_severity > current_severity:
        selected = batch.rag_status
        reason = batch.rag_degradation_reason
        trace = dict(batch.rag_trace)
        fallback = batch.fallback_strategy
    elif batch_severity < current_severity:
        selected = current
        reason = state.get("rag_degradation_reason")
        trace = dict(state.get("rag_trace") or {})
        fallback = state.get("fallback_strategy")
    else:
        incoming_meaningful = bool(
            batch.rag_degradation_reason
            or batch.rag_trace
            or batch.fallback_strategy
        )
        selected = batch.rag_status if incoming_meaningful else current
        reason = batch.rag_degradation_reason or state.get("rag_degradation_reason")
        trace = dict(batch.rag_trace or state.get("rag_trace") or {})
        fallback = batch.fallback_strategy or state.get("fallback_strategy")
    return {
        "rag_status": selected,
        "rag_degradation_reason": reason,
        "rag_trace": trace,
        "rag_attempted": bool(state.get("rag_attempted")) or batch.rag_status != "not_applicable",
        "fallback_strategy": fallback,
    }


def resolve_retrieval_scopes(
    user_query: str,
    intent: str | None,
    retrieval_scopes: list[str] | None,
) -> list[str]:
    supplied = [str(scope).strip() for scope in retrieval_scopes or [] if str(scope).strip()]
    unknown = sorted(set(supplied) - ALLOWED_RETRIEVAL_SCOPES)
    if unknown:
        raise ValueError(f"Unsupported retrieval scope: {unknown[0]}")
    if supplied:
        return supplied

    normalized = user_query.casefold()
    groups = set(INTENT_SCOPE_GROUPS.get(str(intent or "").casefold(), ()))
    for group, cues in SCOPE_CUES.items():
        if any(cue in normalized for cue in cues):
            groups.add(group)
    inferred: list[str] = []
    for scope in INFERRED_SCOPE_ORDER:
        if scope in {"code", "code_symbols", "call_graph"}:
            if "code" in groups:
                inferred.append(scope)
        elif scope in groups:
            inferred.append(scope)
    return inferred or ["docs"]


def _allow_external_rag(state: DeepResearchState) -> bool:
    return str(state.get("rag_status") or "") not in RAG_OUTAGE_STATUSES


def _dedupe_context(items: list[dict[str, object]]) -> list[dict[str, object]]:
    deduped: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in items:
        key = str(item.get("citation") or f"{item.get('path')}:{item.get('line_start')}")
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _query_tokens(text: str) -> set[str]:
    normalized = text.replace("_", " ").replace("-", " ").replace("/", " ")
    return {token.lower() for token in normalized.split() if len(token) > 2}


def _evidence_confidence(query: str, item: dict[str, object]) -> tuple[float, bool]:
    haystack = " ".join(
        str(item.get(key) or "")
        for key in ("path", "title", "symbol", "content", "match_reason", "citation")
    ).lower()
    tokens = _query_tokens(query)
    if not tokens:
        return 0.0, False
    overlap = len([token for token in tokens if token in haystack])
    base_score = float(item.get("score") or 0.0)
    confidence = min(0.95, (overlap / max(1, len(tokens))) * 0.7 + min(base_score / 3.0, 0.25))
    return round(confidence, 4), confidence >= MIN_SUPPORT_CONFIDENCE


def _extract_claim(item: dict[str, object]) -> str:
    title = str(item.get("title") or item.get("path") or "unknown source")
    citation = str(item.get("citation") or "")
    return f"{title} 提供了与问题相关的资料证据（{citation}）。"


def _extract_conflict_key(item: dict[str, object]) -> str | None:
    content = str(item.get("content") or "").lower()
    explicit_markers = (
        "conflict:",
        "conflict detected",
        "conflicting conclusion",
        "contradictory conclusion",
        "mutually exclusive",
        "结论冲突",
        "相互矛盾",
        "互相矛盾",
    )
    if any(marker in content for marker in explicit_markers):
        return str(item.get("path") or item.get("citation") or "conflict")
    return None


def initial_search_node(state: DeepResearchState) -> DeepResearchState:
    query = state.get("normalized_query") or state["user_query"]
    batch = retrieve_context_batch_for_scopes(
        query,
        state.get("retrieval_scopes", []),
        top_k=8,
        allow_external_rag=_allow_external_rag(state),
    )
    return {
        "current_query": query,
        "current_round": 1,
        "research_rounds": 1,
        "round_queries": [query],
        "retrieved_context": _dedupe_context(batch.hits),
        "max_rounds": state.get("max_rounds", MAX_RESEARCH_ROUNDS),
        **_merge_rag_state(state, batch),
    }


def reader_node(state: DeepResearchState) -> DeepResearchState:
    query = state["user_query"]
    evidence: list[dict[str, object]] = []
    for item in state.get("retrieved_context", []):
        confidence, supports_query = _evidence_confidence(query, item)
        if not item.get("citation") or not supports_query:
            continue
        evidence.append(
            {
                "claim": _extract_claim(item),
                "citation": item.get("citation"),
                "source_type": item.get("source_type"),
                "confidence": confidence,
                "supports_query": True,
                "conflict_key": _extract_conflict_key(item),
            }
        )
    return {"research_evidence": evidence}


def gap_analyzer_node(state: DeepResearchState) -> DeepResearchState:
    evidence = [
        item
        for item in state.get("research_evidence", [])
        if item.get("supports_query") and item.get("citation")
    ]
    citation_count = len({str(item.get("citation")) for item in evidence})
    evidence_count = len(evidence)
    avg_confidence = round(
        sum(float(item.get("confidence") or 0.0) for item in evidence) / max(1, evidence_count),
        4,
    )
    evidence_score = round(
        min(1.0, evidence_count / MIN_EVIDENCE_COUNT) * 0.4
        + min(1.0, citation_count / MIN_CITATION_COUNT) * 0.25
        + min(1.0, avg_confidence / MIN_AVERAGE_CONFIDENCE) * 0.35,
        4,
    )
    gaps: list[str] = []
    if evidence_count < MIN_EVIDENCE_COUNT:
        gaps.append(f"有效证据不足：需要至少 {MIN_EVIDENCE_COUNT} 条，当前 {evidence_count} 条。")
    if citation_count < MIN_CITATION_COUNT:
        gaps.append(f"引用覆盖不足：需要至少 {MIN_CITATION_COUNT} 个 citation，当前 {citation_count} 个。")
    if avg_confidence < MIN_AVERAGE_CONFIDENCE:
        gaps.append(f"平均证据置信度不足：需要至少 {MIN_AVERAGE_CONFIDENCE:.2f}，当前 {avg_confidence:.2f}。")
    conflicts = [
        {
            "conflict_key": item.get("conflict_key"),
            "citation": item.get("citation"),
            "status": "needs_verification",
        }
        for item in evidence
        if item.get("conflict_key")
    ]
    status = "sufficient" if not gaps and not conflicts else "insufficient"
    next_action = "complete"
    if conflicts and not state.get("conflict_checked"):
        next_action = "verify_conflicts"
    elif gaps and int(state.get("current_round", 1)) < int(state.get("max_rounds", MAX_RESEARCH_ROUNDS)):
        next_action = "replan"
    return {
        "evidence_score": evidence_score,
        "gaps": gaps,
        "conflicts": conflicts,
        "retrieval_quality": {
            "status": status,
            "evidence_count": evidence_count,
            "citation_count": citation_count,
            "average_confidence": avg_confidence,
            "min_evidence_count": MIN_EVIDENCE_COUNT,
            "min_citation_count": MIN_CITATION_COUNT,
            "min_average_confidence": MIN_AVERAGE_CONFIDENCE,
        },
        "next_action": next_action,
    }


def replanner_node(state: DeepResearchState) -> DeepResearchState:
    gaps = " ".join(state.get("gaps", []))
    next_query = f"{state['user_query']} {gaps} evidence citation architecture workflow"
    round_queries = list(state.get("round_queries", []))
    round_queries.append(next_query)
    return {
        "current_query": next_query,
        "current_round": int(state.get("current_round", 1)) + 1,
        "research_rounds": int(state.get("research_rounds", 1)) + 1,
        "round_queries": round_queries,
    }


def next_search_node(state: DeepResearchState) -> DeepResearchState:
    batch = retrieve_context_batch_for_scopes(
        state["current_query"],
        state.get("retrieval_scopes", []),
        top_k=8,
        allow_external_rag=_allow_external_rag(state),
    )
    merged = _dedupe_context(list(state.get("retrieved_context", [])) + batch.hits)
    return {"retrieved_context": merged, **_merge_rag_state(state, batch)}


def conflict_verification_search_node(state: DeepResearchState) -> DeepResearchState:
    conflict_terms = " ".join(str(item.get("conflict_key") or "") for item in state.get("conflicts", []))
    query = f"{state['user_query']} {conflict_terms} conflict verification contradiction"
    batch = retrieve_context_batch_for_scopes(
        query,
        state.get("retrieval_scopes", []),
        top_k=6,
        allow_external_rag=_allow_external_rag(state),
    )
    conflicts = [
        {**item, "status": "verified" if batch.hits else "unverified"}
        for item in state.get("conflicts", [])
    ]
    return {
        "current_query": query,
        "retrieved_context": _dedupe_context(list(state.get("retrieved_context", [])) + batch.hits),
        "conflicts": conflicts,
        "conflict_checked": True,
        **_merge_rag_state(state, batch),
    }


def complete_node(state: DeepResearchState) -> DeepResearchState:
    quality = dict(state.get("retrieval_quality", {}))
    if state.get("gaps") or state.get("conflicts"):
        quality["status"] = "insufficient"
    else:
        quality["status"] = "sufficient"
    return {
        "retrieval_quality": quality,
        "research_rounds": int(state.get("research_rounds", 1)),
        "workflow_status": "context_retrieved",
    }


def _route_after_gap_analysis(state: DeepResearchState) -> str:
    return str(state.get("next_action") or "complete")


@lru_cache(maxsize=1)
def build_deepresearch_retrieval_graph():
    graph = StateGraph(DeepResearchState)
    graph.add_node("initial_search", initial_search_node)
    graph.add_node("reader", reader_node)
    graph.add_node("gap_analyzer", gap_analyzer_node)
    graph.add_node("replanner", replanner_node)
    graph.add_node("next_search", next_search_node)
    graph.add_node("conflict_verification_search", conflict_verification_search_node)
    graph.add_node("complete", complete_node)
    graph.add_edge(START, "initial_search")
    graph.add_edge("initial_search", "reader")
    graph.add_edge("reader", "gap_analyzer")
    graph.add_conditional_edges(
        "gap_analyzer",
        _route_after_gap_analysis,
        {
            "replan": "replanner",
            "verify_conflicts": "conflict_verification_search",
            "complete": "complete",
        },
    )
    graph.add_edge("replanner", "next_search")
    graph.add_edge("next_search", "reader")
    graph.add_edge("conflict_verification_search", "reader")
    graph.add_edge("complete", END)
    return graph.compile()


def run_deepresearch_retrieval(
    *,
    user_query: str,
    intent: str | None = None,
    normalized_query: str | None = None,
    retrieval_scopes: list[str] | None = None,
    task_plan: list[str] | None = None,
) -> dict[str, object]:
    resolved_scopes = resolve_retrieval_scopes(user_query, intent, retrieval_scopes)
    initial_state: DeepResearchState = {
        "user_query": user_query,
        "intent": intent or "unknown",
        "normalized_query": normalized_query or user_query,
        "retrieval_scopes": resolved_scopes,
        "task_plan": task_plan or [],
        "max_rounds": MAX_RESEARCH_ROUNDS,
    }
    final_state = build_deepresearch_retrieval_graph().invoke(initial_state)
    return {
        "retrieved_context": final_state.get("retrieved_context", []),
        "research_evidence": final_state.get("research_evidence", []),
        "research_rounds": final_state.get("research_rounds", 1),
        "evidence_score": final_state.get("evidence_score", 0.0),
        "gaps": final_state.get("gaps", []),
        "conflicts": final_state.get("conflicts", []),
        "retrieval_quality": final_state.get("retrieval_quality", {"status": "insufficient"}),
        "rag_status": final_state.get("rag_status", "not_applicable"),
        "rag_degradation_reason": final_state.get("rag_degradation_reason"),
        "rag_trace": final_state.get("rag_trace", {}),
        "rag_attempted": final_state.get("rag_attempted", False),
        "fallback_strategy": final_state.get("fallback_strategy"),
        "workflow_status": final_state.get("workflow_status", "context_retrieved"),
    }
