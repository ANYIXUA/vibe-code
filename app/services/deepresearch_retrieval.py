from __future__ import annotations

from functools import lru_cache
import logging
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from app.core.runtime import get_runtime
from app.services.codeagent_retrieval import RetrievalBatch, retrieve_context_batch_for_scopes
from app.services.codeagent_web_provider import WEB_REQUESTS_PER_SEARCH
from app.services.model_governance import current_model_context, remaining_execution_seconds


logger = logging.getLogger(__name__)


MIN_EVIDENCE_COUNT = 3
MIN_CITATION_COUNT = 2
MIN_AVERAGE_CONFIDENCE = 0.55
MIN_SUPPORT_CONFIDENCE = 0.45
MAX_RESEARCH_ROUNDS = 3
RETRIEVAL_OUTAGE_STATUSES = {"unavailable", "disabled", "bad_response"}
RAG_STATUS_SEVERITY = {
    "not_applicable": 0,
    "ok": 1,
    "degraded": 2,
    "disabled": 3,
    "bad_response": 3,
    "unavailable": 3,
}
ALLOWED_RETRIEVAL_SCOPES = frozenset(
    {"docs", "standards", "schema", "api_docs", "code", "code_symbols", "call_graph", "web"}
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
    """单次检索的业务状态；不持有父任务生命周期，也不保存跨调用研究检查点。"""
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
    web_status: str
    web_degradation_reason: str | None
    web_requests_remaining: int


def _retrieve_batch(query: str, scopes: list[str], *, top_k: int, allow_external_rag: bool) -> RetrievalBatch:
    # 同步检索返回后再次检查，迟到结果不能驱动下一轮或被当作成功研究结果。
    remaining_execution_seconds()
    batch = retrieve_context_batch_for_scopes(query, scopes, top_k=top_k, allow_external_rag=allow_external_rag)
    remaining_execution_seconds()
    return batch


# 跨轮保留 RAG 降级信息，并累计公网检索状态和请求预算。
def _merge_retrieval_state(state: DeepResearchState, batch: RetrievalBatch) -> dict[str, object]:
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
    searched_web = batch.web_status != "not_applicable"
    remaining_web_requests = state.get("web_requests_remaining", WEB_REQUESTS_PER_SEARCH)
    prior_web_status = state.get("web_status", "not_applicable")
    update_web_status = searched_web and not (prior_web_status == "ok" and batch.web_status == "empty")
    return {
        "web_status": batch.web_status if update_web_status else prior_web_status,
        "web_degradation_reason": (
            batch.web_degradation_reason if update_web_status else state.get("web_degradation_reason")
        ),
        "web_requests_remaining": remaining_web_requests - (WEB_REQUESTS_PER_SEARCH if searched_web else 0),
        "rag_status": selected,
        "rag_degradation_reason": reason,
        "rag_trace": trace,
        "rag_attempted": bool(state.get("rag_attempted")) or batch.rag_status != "not_applicable",
        "fallback_strategy": fallback,
    }


# 校验显式检索范围；缺省时按意图和问题线索推断稳定有序的范围。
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


# 外部 RAG 已报告不可用后，阻止后续轮次重复请求该服务。
def _allow_external_rag(state: DeepResearchState) -> bool:
    return str(state.get("rag_status") or "") not in RETRIEVAL_OUTAGE_STATUSES


def _active_scopes(state: DeepResearchState) -> list[str]:
    scopes = state.get("retrieval_scopes", [])
    if (state.get("web_requests_remaining", WEB_REQUESTS_PER_SEARCH) < WEB_REQUESTS_PER_SEARCH
            or state.get("web_status") in RETRIEVAL_OUTAGE_STATUSES):
        return [scope for scope in scopes if scope != "web"]
    return scopes


# 按引用或路径行号去重多轮检索上下文，保留首次出现顺序。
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


# 规范化下划线、连字符和路径分隔符，提取用于证据匹配的查询词。
def _query_tokens(text: str) -> set[str]:
    normalized = text.replace("_", " ").replace("-", " ").replace("/", " ")
    return {token.lower() for token in normalized.split() if len(token) > 2}


# 结合查询词覆盖和检索分数估算证据置信度，判断是否支持当前问题。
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


# 依据来源标题和引用构造资料相关性的证据说明。
def _extract_claim(item: dict[str, object]) -> str:
    title = str(item.get("title") or item.get("path") or "unknown source")
    citation = str(item.get("citation") or "")
    return f"{title} 提供了与问题相关的资料证据（{citation}）。"


# 检查内容中的显式冲突标记，并用路径或引用标识待验证来源。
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


# 执行第一轮范围检索，初始化轮数、查询记录和 RAG 状态。
def initial_search_node(state: DeepResearchState) -> DeepResearchState:
    query = state.get("normalized_query") or state["user_query"]
    batch = _retrieve_batch(
        query,
        _active_scopes(state),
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
        **_merge_retrieval_state(state, batch),
    }


# 过滤无引用或相关度不足的命中，整理带置信度与冲突标记的证据。
def reader_node(state: DeepResearchState) -> DeepResearchState:
    query = state["user_query"]
    evidence: list[dict[str, object]] = []
    for item in state.get("retrieved_context", []):
        # 只有具备引用且与问题达到相关度门槛的命中，才进入后续质量统计。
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


# 按证据数量、引用覆盖和平均置信度评估质量，决定补检、核验或结束。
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
    can_search = bool(_active_scopes(state)) or not state.get("retrieval_scopes")
    if can_search and conflicts and not state.get("conflict_checked"):
        next_action = "verify_conflicts"
    elif can_search and gaps and int(state.get("current_round", 1)) < int(state.get("max_rounds", MAX_RESEARCH_ROUNDS)):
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


# 将当前证据缺口加入下一轮查询，并累计研究轮数。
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


# 执行重新规划的检索，将新旧结果去重合并并累计 RAG 状态。
def next_search_node(state: DeepResearchState) -> DeepResearchState:
    batch = _retrieve_batch(
        state["current_query"],
        _active_scopes(state),
        top_k=8,
        allow_external_rag=_allow_external_rag(state),
    )
    merged = _dedupe_context(list(state.get("retrieved_context", [])) + batch.hits)
    return {"retrieved_context": merged, **_merge_retrieval_state(state, batch)}


# 围绕显式冲突再次检索，按是否召回结果记录核验状态。
def conflict_verification_search_node(state: DeepResearchState) -> DeepResearchState:
    conflict_terms = " ".join(str(item.get("conflict_key") or "") for item in state.get("conflicts", []))
    query = f"{state['user_query']} {conflict_terms} conflict verification contradiction"
    scopes = _active_scopes(state)
    # 混合检索的冲突键可能含有内部路径或引用，只交给非公网来源核查。
    if set(scopes) != {"web"}:
        scopes = [scope for scope in scopes if scope != "web"]
    batch = _retrieve_batch(
        query,
        scopes,
        top_k=6,
        allow_external_rag=_allow_external_rag(state),
    )
    # 此处按是否获得补充命中标记核验状态；并未用语义比较消除原始冲突。
    conflicts = [
        {**item, "status": "verified" if batch.hits else "unverified"}
        for item in state.get("conflicts", [])
    ]
    return {
        "current_query": query,
        "retrieved_context": _dedupe_context(list(state.get("retrieved_context", [])) + batch.hits),
        "conflicts": conflicts,
        "conflict_checked": True,
        **_merge_retrieval_state(state, batch),
    }


# 保留未消除的缺口与冲突，将研究结果标记为已取得上下文。
def complete_node(state: DeepResearchState) -> DeepResearchState:
    remaining_execution_seconds()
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


# 读取质量分析阶段的下一步决策，缺省结束研究。
def _route_after_gap_analysis(state: DeepResearchState) -> str:
    return str(state.get("next_action") or "complete")


# 装配并缓存初检、阅读、缺口分析、补检及冲突核验的状态图。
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


# 推断检索范围并执行有轮数上限的研究图，返回证据质量和降级信息。
def run_deepresearch_retrieval(
    *,
    user_query: str,
    intent: str | None = None,
    normalized_query: str | None = None,
    retrieval_scopes: list[str] | None = None,
    task_plan: list[str] | None = None,
) -> dict[str, object]:
    resolved_scopes = resolve_retrieval_scopes(user_query, intent, retrieval_scopes)
    remaining_execution_seconds()
    context = current_model_context()
    # 复用父调用标识，不另建研究执行记录，也不把完整证据写入日志。
    logger.info("DeepResearch invocation", extra={
        "event": "deepresearch_started", "task_id": context.task_id,
        "metadata": {"tenant_id": context.tenant_id, "tool_call_id": context.tool_call_id,
                     "execution_claim_id": context.execution_claim_id},
    })
    initial_state: DeepResearchState = {
        "user_query": user_query,
        "intent": intent or "unknown",
        "normalized_query": normalized_query or user_query,
        "retrieval_scopes": resolved_scopes,
        "task_plan": task_plan or [],
        "max_rounds": MAX_RESEARCH_ROUNDS,
    }
    if "web" in resolved_scopes:
        initial_state["web_requests_remaining"] = get_runtime().settings.web_research_max_requests
    # 常规补检受配置轮数限制，冲突核验可额外执行一次；终态保留证据不足和冲突信息。
    final_state = build_deepresearch_retrieval_graph().invoke(initial_state)
    remaining_execution_seconds()
    return {
        "retrieved_context": final_state.get("retrieved_context", []),
        "research_evidence": final_state.get("research_evidence", []),
        "research_rounds": final_state.get("research_rounds", 1),
        "evidence_score": final_state.get("evidence_score", 0.0),
        "gaps": final_state.get("gaps", []),
        "conflicts": final_state.get("conflicts", []),
        "retrieval_quality": final_state.get("retrieval_quality", {"status": "insufficient"}),
        "rag_status": final_state.get("rag_status", "not_applicable"),
        "web_status": final_state.get("web_status", "not_applicable"),
        "web_degradation_reason": final_state.get("web_degradation_reason"),
        "rag_degradation_reason": final_state.get("rag_degradation_reason"),
        "rag_trace": final_state.get("rag_trace", {}),
        "rag_attempted": final_state.get("rag_attempted", False),
        "fallback_strategy": final_state.get("fallback_strategy"),
        "workflow_status": final_state.get("workflow_status", "context_retrieved"),
    }
