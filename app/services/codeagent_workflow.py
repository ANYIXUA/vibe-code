from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from functools import lru_cache
from typing import Callable, Iterator, Literal, Mapping, TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.observability import (
    record_agent_node_duration,
    record_answer_citation_ratio,
    record_retrieval_results,
)
from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask, DEFAULT_TENANT_ID
from app.services.codeagent_intent import classify_codeagent_intent
from app.services.codeagent_plan_executor import (
    create_initial_plan,
    current_plan_step,
    evaluate_planner_decision,
    execute_react_action,
    executor_react_step,
)
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.opencode_agent_config import (
    get_agent_profile,
    serialize_agent_profile,
)
from app.services.qwen_client import QwenClientError, get_qwen_client


ContextQuality = Literal["high", "low", "none"]
SearchSource = Literal["internal_rag", "web_search", "runtime_tools"]

HIGH_CONTEXT_THRESHOLD = 0.75
LOW_CONTEXT_THRESHOLD = 0.4
WEB_CONTEXT_THRESHOLD = 0.75
DEGRADED_CONTEXT_STEP_ID = "step-context-degrade"
LOW_CONTEXT_PROMPT_CONSTRAINT = (
    "注意：当前检索到的参考文档置信度较低（已在回答中标注）。"
    "你必须在回答中包含‘免责声明/风险提示’，并加倍通过代码 Grep 和日志工具来验证文档中的假说。"
)
NONE_CONTEXT_PROMPT_CONSTRAINT = (
    "注意：内部知识库完全没有关于此问题的文档支持！严禁编造或推理过度。"
    "你必须完全依赖当前的 MCP 日志工具和源码工具进行纯事实诊断。"
    "如果通过工具仍无法定位，请直接输出标准拒绝话术并建议用户‘一键转人工或呼叫专家’，"
    "并保持 State 的异常标记以便前端渲染警告卡片。"
)


class CodeAgentState(TypedDict, total=False):
    user_query: str
    requested_by: str
    user_role: str
    agent_name: str
    agent: dict[str, object]
    intent: str
    normalized_query: str
    retrieval_scopes: list[str]
    executable_tools: list[str]
    risk_level: str
    confidence: float
    route_reason: str
    route_type: str
    intent_reason: list[dict[str, object]]
    human_review_required: bool
    tool_policies: dict[str, dict[str, object]]
    task_plan: list[str]
    retrieved_context: list[dict[str, object]]
    research_evidence: list[dict[str, object]]
    research_rounds: int
    evidence_score: float
    gaps: list[str]
    conflicts: list[dict[str, object]]
    retrieval_quality: dict[str, object]
    rerank_score: float
    context_quality: ContextQuality
    is_hallucination_risk: bool
    search_source: SearchSource
    web_search_results: list[dict[str, object]]
    web_search_quality: dict[str, object]
    code_refs: list[dict[str, object]]
    tool_results: list[dict[str, object]]
    mcp_tool_calls: list[dict[str, object]]
    plan: list[dict[str, object]]
    current_step_index: int
    executor_reports: list[dict[str, object]]
    planner_decision: dict[str, object]
    react_trace: list[dict[str, object]]
    review_result: dict[str, object]
    refusal_response: dict[str, object]
    final_answer: str
    workflow_status: str
    task_id: str
    session_id: str
    tenant_id: str
    permission_tags: list[str]
    tool_gateway: ToolPolicyGateway


class RefusalResponse(TypedDict):
    status: Literal["refused"]
    reason_code: str
    message: str
    suggested_action: str
    context_quality: ContextQuality
    rerank_score: float
    is_hallucination_risk: bool
    search_source: SearchSource
    gaps: list[str]


def _route_type_for_intent(intent: str) -> str:
    return "direct_llm" if intent == "general_knowledge" else "plan_executor"


def _task_plan_for_route(
    *,
    route_type: str,
    agent_name: str,
    intent: str,
    risk_level: str,
    confidence: float,
    scopes: list[str],
    tools: list[str],
) -> list[str]:
    if route_type == "direct_llm":
        return [
            f"Run as agent={agent_name}.",
            f"Route intent={intent} to Direct LLM, risk={risk_level}, confidence={confidence:.2f}.",
            "Skip project retrieval, source scanning and runtime tools.",
            "Return a concise direct answer.",
        ]
    return [
        f"Run as agent={agent_name}.",
        f"Route intent={intent} to Plan-to-Executor, risk={risk_level}, confidence={confidence:.2f}.",
        "Planner dispatches one PlanStep at a time; Executor uses ReAct through MCP tools.",
        f"Retrieve scopes: {', '.join(scopes) or 'none'}.",
        f"Governed runtime tools: {', '.join(tools) or 'none'}.",
        "Planner reviews ExecutorReports before final answer generation.",
    ]


def intent_router_node(state: CodeAgentState) -> CodeAgentState:
    query = state["user_query"]
    intent_result = classify_codeagent_intent(query)
    agent = get_agent_profile(state.get("agent_name"))
    route_type = _route_type_for_intent(intent_result.intent)
    return {
        "agent_name": agent.name,
        "agent": serialize_agent_profile(agent),
        "intent": intent_result.intent,
        "normalized_query": intent_result.normalized_query,
        "retrieval_scopes": intent_result.retrieval_scopes,
        "executable_tools": intent_result.executable_tools,
        "risk_level": intent_result.risk_level,
        "confidence": intent_result.confidence,
        "route_reason": intent_result.route_reason,
        "route_type": route_type,
        "intent_reason": intent_result.reason,
        "human_review_required": intent_result.human_review_required,
        "tool_policies": intent_result.tool_policies,
        "task_plan": _task_plan_for_route(
            route_type=route_type,
            agent_name=agent.name,
            intent=intent_result.intent,
            risk_level=intent_result.risk_level,
            confidence=intent_result.confidence,
            scopes=intent_result.retrieval_scopes,
            tools=intent_result.executable_tools,
        ),
        "mcp_tool_calls": list(state.get("mcp_tool_calls", [])),
        "workflow_status": "intent_routed",
    }


def planner_node(state: CodeAgentState) -> CodeAgentState:
    if not state.get("plan"):
        update = intent_router_node(state)
        if update.get("route_type") == "direct_llm":
            update["workflow_status"] = "direct_answer_ready"
            return update
        intent_result = classify_codeagent_intent(state["user_query"])
        plan = create_initial_plan(intent_result, str(update.get("agent_name") or state.get("agent_name") or "general"))
        update.update(
            {
                "route_type": "plan_executor",
                "task_plan": [step["objective"] for step in plan],
                "plan": plan,
                "current_step_index": 0,
                "executor_reports": [],
                "react_trace": [],
                "mcp_tool_calls": list(state.get("mcp_tool_calls", [])),
                "tool_results": list(state.get("tool_results", [])),
                "workflow_status": "plan_step_ready" if plan else "answer_generated",
            }
        )
        return update

    if _web_search_is_sufficient(state):
        decision = {
            "action": "finish_with_answer",
            "reason": "External web search found a high-confidence technical match; skip heavier runtime tools.",
            "next_step_id": None,
            "revised_plan": None,
        }
        return _finalize_plan_executor_answer(state, decision)

    decision = evaluate_planner_decision(state)
    action = decision["action"]
    if action == "continue_next_step":
        next_step = current_plan_step(state)
        return {
            "planner_decision": decision,
            "current_step_index": _index_for_step(list(state.get("plan") or []), next_step["id"]) if next_step else 0,
            "workflow_status": "plan_step_ready",
        }
    if action == "finish_with_answer":
        return _finalize_plan_executor_answer(state, decision)
    if action == "human_confirm_required":
        return {"planner_decision": decision, "workflow_status": "human_confirm_required"}
    quality = state.get("retrieval_quality", {})
    status = "retrieval_blocked" if quality.get("status") == "insufficient" else "execution_blocked"
    return {"planner_decision": decision, "workflow_status": status}


def direct_llm_node(state: CodeAgentState) -> CodeAgentState:
    record_retrieval_results([])
    return {
        "retrieved_context": [],
        "research_evidence": [],
        "research_rounds": 0,
        "evidence_score": 0.0,
        "gaps": [],
        "conflicts": [],
        "tool_results": [],
        "mcp_tool_calls": list(state.get("mcp_tool_calls", [])),
        "retrieval_quality": {
            "status": "not_required",
            "reason": "direct_llm_intent_route",
            "evidence_count": 0,
            "citation_count": 0,
            "average_confidence": 0.0,
        },
        "rerank_score": 0.0,
        "context_quality": "none",
        "is_hallucination_risk": False,
        "search_source": "internal_rag",
        "final_answer": _generate_direct_qwen_answer(state),
        "workflow_status": "answer_generated",
    }


def context_evaluator_node(state: CodeAgentState) -> CodeAgentState:
    retrieved_context = list(state.get("retrieved_context") or [])
    rerank_score = _highest_rerank_score(state) if retrieved_context else 0.0
    if not retrieved_context or rerank_score < LOW_CONTEXT_THRESHOLD:
        context_quality: ContextQuality = "none"
    elif rerank_score < HIGH_CONTEXT_THRESHOLD:
        context_quality = "low"
    else:
        context_quality = "high"
    is_hallucination_risk = context_quality in {"low", "none"}
    retrieval_quality = dict(state.get("retrieval_quality") or {})
    retrieval_quality.update(
        {
            "rerank_score": rerank_score,
            "context_quality": context_quality,
            "is_hallucination_risk": is_hallucination_risk,
            "search_source": "internal_rag",
        }
    )
    return {
        "rerank_score": rerank_score,
        "context_quality": context_quality,
        "is_hallucination_risk": is_hallucination_risk,
        "search_source": "internal_rag",
        "retrieval_quality": retrieval_quality,
    }


def web_search_node(state: CodeAgentState) -> CodeAgentState:
    query = _web_search_query_for_state(state)
    observation = execute_react_action(
        state,
        {"tool": "web_search_engine", "args": {"query": query}},
        _tool_gateway_for_state(state),
        step_id="web-search",
        iteration=1,
    )
    result = dict(observation.get("result") or {})
    quality = _web_search_quality(str(observation.get("status") or "failed"), result)
    sufficient = quality.get("status") == "sufficient"
    trace = dict(observation)
    retrieval_quality = dict(state.get("retrieval_quality") or {})
    retrieval_quality["web_search_quality"] = quality
    next_context_quality: ContextQuality = "high" if sufficient else state.get("context_quality", "none")
    return {
        "web_search_results": list(result.get("results") or []),
        "web_search_quality": quality,
        "search_source": "web_search",
        "context_quality": next_context_quality,
        "is_hallucination_risk": not sufficient,
        "retrieval_quality": retrieval_quality,
        "mcp_tool_calls": list(state.get("mcp_tool_calls", [])) + [trace],
        "workflow_status": "web_search_sufficient" if sufficient else "web_search_insufficient",
    }


def runtime_exploration_node(state: CodeAgentState) -> CodeAgentState:
    plan = [dict(step) for step in list(state.get("plan") or [])]
    if not _has_degraded_context_step(plan):
        insert_at = min(int(state.get("current_step_index") or 0) + 1, len(plan))
        plan.insert(insert_at, _build_degraded_context_step(state))
    return {
        "plan": plan,
        "task_plan": [str(step.get("objective") or step.get("title") or "") for step in plan],
        "search_source": "runtime_tools",
        "workflow_status": "plan_step_ready",
    }


def degraded_context_node(state: CodeAgentState) -> CodeAgentState:
    return runtime_exploration_node(state)


def _web_search_query_for_state(state: Mapping[str, object]) -> str:
    query = str(state.get("normalized_query") or state.get("user_query") or "")
    gaps = " ".join(str(item) for item in list(state.get("gaps") or [])[:2])
    return " ".join(part for part in [query, gaps, "github stackoverflow issue fix"] if part).strip()


def _web_search_quality(status: str, result: Mapping[str, object]) -> dict[str, object]:
    max_score = _bounded_score(result.get("max_score"))
    result_count = int(result.get("result_count") or len(list(result.get("results") or [])))
    is_sufficient = status == "success" and result_count > 0 and max_score >= WEB_CONTEXT_THRESHOLD
    return {
        "status": "sufficient" if is_sufficient else "insufficient",
        "result_count": result_count,
        "max_score": max_score,
        "min_score": WEB_CONTEXT_THRESHOLD,
        "reason": "matched_external_technical_solution" if is_sufficient else "no_high_confidence_external_result",
    }


def _highest_rerank_score(state: Mapping[str, object]) -> float:
    scores: list[float] = []
    for item in list(state.get("retrieved_context") or []):
        if isinstance(item, dict):
            scores.extend(
                _bounded_score(item.get(key))
                for key in ("rerank_score", "retrieval_score", "score", "confidence")
            )
    for item in list(state.get("research_evidence") or []):
        if isinstance(item, dict):
            scores.append(_bounded_score(item.get("confidence")))
    return round(max(scores) if scores else 0.0, 4)


def _bounded_score(value: object) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return min(1.0, max(0.0, number))


def _has_degraded_context_step(plan: list[dict[str, object]]) -> bool:
    return any(step.get("id") == DEGRADED_CONTEXT_STEP_ID for step in plan)


def _build_degraded_context_step(state: Mapping[str, object]) -> dict[str, object]:
    allowed_tools = ["grep_search_pattern", "code_symbol_search"]
    executable_tools = set(str(tool) for tool in list(state.get("executable_tools") or []))
    if "log_query" in executable_tools:
        allowed_tools.extend(["fetch_latest_logs", "log_query"])
    return {
        "id": DEGRADED_CONTEXT_STEP_ID,
        "title": "Collect live evidence after weak RAG",
        "objective": (
            "RAG context is low or missing; reduce static document reliance and verify with MCP "
            "source grep, code symbols, and runtime logs when the intent already requires runtime evidence."
        ),
        "allowed_tools": allowed_tools,
        "success_criteria": [
            "live source or runtime evidence supports the answer",
            "if no live evidence is found, answer must refuse instead of guessing",
        ],
        "expected_observations": ["grep_matches", "code_refs", "runtime_logs"],
        "risk_level": str(state.get("risk_level") or "medium"),
        "max_iterations": len(allowed_tools),
        "status": "pending",
    }


def _index_for_step(plan: list[dict[str, object]], step_id: str) -> int:
    for index, step in enumerate(plan):
        if step.get("id") == step_id:
            return index
    return 0


def _review_plan_executor_result(state: CodeAgentState) -> CodeAgentState:
    tool_results = state.get("tool_results", [])
    need_human_confirm = any(bool(item.get("requires_human_confirm")) for item in tool_results)
    has_sensitive_tool = any(
        item.get("tool") == "readonly_sql_query" and item.get("permission_action") != "deny"
        for item in tool_results
    )
    tool_failed = any(item.get("status") in {"failed", "blocked", "permission_denied"} for item in tool_results)
    retrieval_quality = state.get("retrieval_quality", {})
    retrieval_status = retrieval_quality.get("status")
    retrieval_insufficient = retrieval_status == "insufficient"
    context_quality = state.get("context_quality", "high")
    hallucination_risk = bool(state.get("is_hallucination_risk"))
    has_conflicts = bool(state.get("conflicts", []))
    risk_level = (
        "medium"
        if has_sensitive_tool or tool_failed or retrieval_insufficient or hallucination_risk or has_conflicts
        else state.get("risk_level", "low")
    )
    confidence = (
        0.68
        if tool_failed
        else (
            0.32
            if context_quality == "none"
            else (
                0.58
                if context_quality == "low" or retrieval_insufficient or has_conflicts
                else (0.72 if has_sensitive_tool else 0.80)
            )
        )
    )
    review_result = state.get("review_result", {})
    review_result.update(
        {
            "risk_level": risk_level,
            "confidence": confidence,
            "need_human_confirm": need_human_confirm,
            "retrieval_quality": retrieval_quality,
            "rerank_score": state.get("rerank_score", 0.0),
            "context_quality": context_quality,
            "is_hallucination_risk": hallucination_risk,
            "gaps": state.get("gaps", []),
            "conflicts": state.get("conflicts", []),
            "checks": [
                "Answer must be grounded in retrieved context or tool results.",
                "Tool failures must be disclosed.",
                "Tools marked ask require human confirmation; tools marked deny stay blocked.",
                "DeepResearch retrieval quality must be disclosed when evidence is insufficient.",
                "Low or missing context must trigger MCP source/log verification before final answering.",
                "Conflicting evidence must be separated instead of merged into one conclusion.",
            ],
        }
    )
    return {"risk_level": risk_level, "confidence": confidence, "review_result": review_result, "workflow_status": "result_reviewed"}


def _build_plan_executor_fallback_answer(state: CodeAgentState) -> str:
    refusal = state.get("refusal_response", {})
    if refusal:
        return _format_refusal_response(refusal)
    query = state["user_query"]
    lines = [
        f"# CodeAgent Analysis Report: {query}",
        "",
        f"Requested by: {state.get('requested_by', 'unknown')}",
        f"Intent: {state.get('intent', 'unknown')}",
        f"Risk: {state.get('risk_level', 'low')}",
        f"Confidence: {state.get('confidence', 0.0):.2f}",
        f"Search source: {state.get('search_source', 'internal_rag')}",
        f"Context quality: {state.get('context_quality', 'unknown')}",
        f"Rerank score: {state.get('rerank_score', 0.0):.2f}",
        f"Route reason: {state.get('route_reason', '')}",
        "",
        "## Plan",
    ]
    if state.get("context_quality") == "low":
        lines.extend(["", "## 免责声明/风险提示", LOW_CONTEXT_PROMPT_CONSTRAINT])
    if state.get("context_quality") == "none":
        lines.extend(["", "## 免责声明/风险提示", NONE_CONTEXT_PROMPT_CONSTRAINT])
    lines.extend([f"- {item}" for item in state.get("task_plan", [])])
    lines.extend(["", "## Evidence"])
    for item in state.get("retrieved_context", []):
        lines.append(f"- {item.get('citation')}: {str(item.get('title') or item.get('path'))}")
    lines.extend(["", "## DeepResearch Retrieval"])
    retrieval_quality = state.get("retrieval_quality", {})
    lines.append(f"- Rounds: {state.get('research_rounds', 1)}")
    lines.append(f"- Evidence score: {state.get('evidence_score', 0.0):.2f}")
    lines.append(f"- Quality status: {retrieval_quality.get('status', 'unknown')}")
    for evidence in state.get("research_evidence", []):
        lines.append(
            f"- {evidence.get('citation')}: confidence={float(evidence.get('confidence') or 0.0):.2f}, "
            f"supports_query={evidence.get('supports_query')} - {evidence.get('claim')}"
        )
    if state.get("gaps"):
        lines.append("- 证据不足：")
        for gap in state.get("gaps", []):
            lines.append(f"  - {gap}")
    if state.get("conflicts"):
        lines.append("- 冲突验证：")
        for conflict in state.get("conflicts", []):
            lines.append(f"  - {conflict.get('conflict_key')}: {conflict.get('status')}")
    if state.get("web_search_results"):
        lines.extend(["", "## Web Search"])
        web_quality = state.get("web_search_quality", {})
        lines.append(
            f"- Quality status: {web_quality.get('status', 'unknown')}, "
            f"max_score={float(web_quality.get('max_score') or 0.0):.2f}"
        )
        for item in state.get("web_search_results", [])[:5]:
            lines.append(
                f"- {item.get('title')}: score={float(item.get('score') or 0.0):.2f}, "
                f"source={item.get('source')} - {item.get('url')}"
            )
            if item.get("snippet"):
                lines.append(f"  - {item.get('snippet')}")
    lines.extend(["", "## Code References"])
    for item in _code_refs_for_report(state):
        lines.append(f"- {item.get('citation')}: {item.get('symbol')}")
    lines.extend(["", "## Tool Results"])
    for item in state.get("tool_results", []):
        result = item.get("result") or {}
        summary = result.get("summary", "") if isinstance(result, dict) else ""
        lines.append(f"- {item.get('tool')}: {item.get('status')} {summary}")
    lines.extend(["", "## Review"])
    for item in state.get("review_result", {}).get("checks", []):
        lines.append(f"- {item}")

    total_refs = len(state.get("retrieved_context", [])) + len(_code_refs_for_report(state))
    cited_refs = len(re.findall(r":\d+", "\n".join(lines)))
    record_answer_citation_ratio(cited_refs, max(1, total_refs))
    return "\n".join(lines)


def _code_refs_for_report(state: Mapping[str, object]) -> list[dict[str, object]]:
    code_refs = [dict(item) for item in list(state.get("code_refs") or []) if isinstance(item, dict)]
    seen = {str(item.get("citation") or "") for item in code_refs}
    for tool_result in list(state.get("tool_results") or []):
        if not isinstance(tool_result, dict) or tool_result.get("tool") != "grep_search_pattern":
            continue
        result = tool_result.get("result") if isinstance(tool_result.get("result"), dict) else {}
        for match in list(result.get("matches") or []):
            if not isinstance(match, dict):
                continue
            file_path = str(match.get("file_path") or "")
            line_number = int(match.get("line_number") or 0)
            citation = f"{file_path}:{line_number}" if file_path and line_number else file_path
            if not citation or citation in seen:
                continue
            seen.add(citation)
            code_refs.append(
                {
                    "path": file_path,
                    "symbol": "grep_search_pattern",
                    "citation": citation,
                    "reason": str(match.get("text") or "")[:300],
                }
            )
    return code_refs


def _finalize_plan_executor_answer(
    state: CodeAgentState,
    planner_decision: dict[str, object],
) -> CodeAgentState:
    working_state: CodeAgentState = dict(state)
    review_update = _review_plan_executor_result(working_state)
    working_state.update(review_update)
    if _should_refuse_due_to_no_evidence(working_state):
        refusal = _build_refusal_response(working_state)
        working_state["refusal_response"] = refusal
        fallback = _build_plan_executor_fallback_answer(working_state)
        return {
            **review_update,
            "planner_decision": planner_decision,
            "refusal_response": refusal,
            "final_answer": fallback,
            "workflow_status": "answer_generated",
        }
    fallback = _build_plan_executor_fallback_answer(working_state)
    return {
        **review_update,
        "planner_decision": planner_decision,
        "refusal_response": {},
        "final_answer": _generate_qwen_answer(working_state, fallback),
        "workflow_status": "answer_generated",
    }


def _should_refuse_due_to_no_evidence(state: Mapping[str, object]) -> bool:
    if state.get("context_quality") != "none":
        return False
    if _web_search_is_sufficient(state):
        return False
    if _has_runtime_or_code_evidence(state):
        return False
    return True


def _has_runtime_or_code_evidence(state: Mapping[str, object]) -> bool:
    if list(state.get("code_refs") or []):
        return True
    for item in list(state.get("tool_results") or []):
        if not isinstance(item, dict):
            continue
        result = item.get("result") if isinstance(item.get("result"), dict) else {}
        if _tool_result_has_evidence(result):
            return True
    return False


def _tool_result_has_evidence(result: Mapping[str, object]) -> bool:
    for key in ("matches", "logs", "hits", "symbols"):
        value = result.get(key)
        if isinstance(value, list) and value:
            return True
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    return any(isinstance(data.get(key), list) and data.get(key) for key in ("logs", "tickets", "rows"))


def _build_refusal_response(state: Mapping[str, object]) -> RefusalResponse:
    return {
        "status": "refused",
        "reason_code": "NO_CONTEXT_AND_NO_LIVE_EVIDENCE",
        "message": (
            "内部知识库、联网博查和当前 MCP 源码/日志工具都没有提供足够事实证据，"
            "为避免幻觉，CodeAgent 拒绝继续推断。"
        ),
        "suggested_action": "请一键转人工或呼叫专家，并补充 trace_id、服务名、时间窗口或复现步骤。",
        "context_quality": "none",
        "rerank_score": float(state.get("rerank_score") or 0.0),
        "is_hallucination_risk": True,
        "search_source": "runtime_tools",
        "gaps": [str(item) for item in list(state.get("gaps") or [])],
    }


def _format_refusal_response(refusal: Mapping[str, object]) -> str:
    lines = [
        "# CodeAgent 标准拒绝响应",
        "",
        f"- status: {refusal.get('status')}",
        f"- reason_code: {refusal.get('reason_code')}",
        f"- context_quality: {refusal.get('context_quality')}",
        f"- rerank_score: {float(refusal.get('rerank_score') or 0.0):.2f}",
        f"- search_source: {refusal.get('search_source')}",
        "",
        str(refusal.get("message") or ""),
        "",
        f"建议动作：{refusal.get('suggested_action')}",
    ]
    gaps = list(refusal.get("gaps") or [])
    if gaps:
        lines.append("")
        lines.append("证据缺口：")
        lines.extend(f"- {gap}" for gap in gaps)
    return "\n".join(lines)


def _generate_direct_qwen_answer(state: CodeAgentState) -> str:
    fallback = _fallback_direct_answer(state["user_query"])
    client = get_qwen_client()
    if not client.feature_enabled("qwen_enable_writer"):
        return fallback
    try:
        result = client.chat(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You answer short general engineering concept questions. "
                        "Use Chinese when the user writes Chinese. "
                        "Do not claim you inspected this project's code, logs, database, or retrieved evidence. "
                        "If the user asks about this specific project or a runtime incident, say the CodeAgent "
                        "project workflow is required."
                    ),
                },
                {"role": "user", "content": state["user_query"]},
            ],
            temperature=0.2,
        )
        return result.content
    except QwenClientError:
        return fallback


def _fallback_direct_answer(query: str) -> str:
    normalized_query = query.casefold()
    if re.search(r"(?<!\d)404(?!\d)", normalized_query) or "not found" in normalized_query:
        return (
            "404 Not Found \u8868\u793a\u670d\u52a1\u5668\u6536\u5230\u4e86\u8bf7\u6c42\uff0c"
            "\u4f46\u6ca1\u6709\u627e\u5230\u8bf7\u6c42\u7684\u8d44\u6e90\u6216\u5339\u914d\u7684\u8def\u7531\u3002"
            "\u5e38\u89c1\u539f\u56e0\u662f URL \u5199\u9519\u3001\u8def\u7531\u672a\u914d\u7f6e\u3001"
            "\u8d44\u6e90\u5df2\u5220\u9664\uff0c\u6216\u524d\u540e\u7aef\u8bf7\u6c42\u8def\u5f84\u4e0d\u4e00\u81f4\u3002"
        )
    return (
        "\u8fd9\u662f\u4e00\u4e2a\u901a\u7528\u6280\u672f\u6982\u5ff5\u95ee\u9898\uff0c"
        "\u5f53\u524d\u6a21\u578b\u4e0d\u53ef\u7528\uff0c\u5df2\u8df3\u8fc7\u9879\u76ee\u68c0\u7d22\u95e8\u7981\u3002"
    )


def build_writer_system_prompt(state: Mapping[str, object]) -> str:
    prompt = "You are CodeAgent Writer. Answer using only provided evidence."
    context_quality = state.get("context_quality")
    search_source = state.get("search_source")
    if context_quality == "low":
        prompt = f"{prompt}\n{LOW_CONTEXT_PROMPT_CONSTRAINT}"
    if context_quality == "none":
        prompt = f"{prompt}\n{NONE_CONTEXT_PROMPT_CONSTRAINT}"
    if search_source == "web_search":
        prompt = (
            f"{prompt}\n当前主要证据来源为联网博查结果。你必须标注外部来源，不要把社区结论伪装成本项目事实。"
        )
    if search_source == "runtime_tools":
        prompt = f"{prompt}\n当前主要证据来源为 MCP 源码/日志现场工具。优先陈述可观察事实和无法确认的边界。"
    return prompt


def _generate_qwen_answer(state: CodeAgentState, fallback_answer: str) -> str:
    client = get_qwen_client()
    if not client.feature_enabled("qwen_enable_writer"):
        return fallback_answer
    try:
        result = client.chat(
            messages=[
                {"role": "system", "content": build_writer_system_prompt(state)},
                {"role": "user", "content": f"Evidence: {state}\n\nFallback: {fallback_answer}"},
            ],
            temperature=0.2,
        )
        return result.content
    except QwenClientError:
        return fallback_answer


def executor_react_node(state: CodeAgentState) -> CodeAgentState:
    return executor_react_step(state, _tool_gateway_for_state(state))  # type: ignore[return-value]


def _tool_gateway_for_state(state: Mapping[str, object]) -> ToolPolicyGateway:
    gateway = state.get("tool_gateway")
    if not isinstance(gateway, ToolPolicyGateway) and not hasattr(gateway, "execute"):
        raise RuntimeError("CodeAgent workflow requires a ToolPolicyGateway.")
    return gateway  # type: ignore[return-value]


def _ephemeral_gateway_context(
    *,
    requested_by: str,
    agent_name: str,
    tenant_id: str = DEFAULT_TENANT_ID,
    permission_tags: list[str] | None = None,
    user_role: str = "admin",
) -> tuple[ToolPolicyGateway, CodeAgentTask]:
    """Build an isolated gateway for diagnostic/in-process workflow calls.

    The asynchronous worker always injects its persisted task and database
    session. This local context keeps tests and the diagnostic sync API on the
    same hard gateway boundary without sharing production state.
    """
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    session = ChatSession(owner_username=requested_by, tenant_id=tenant_id)
    db.add(session)
    db.commit()
    db.refresh(session)
    default_tags = {
        "admin": ["public", "runtime:read", "database:read", "audit:read", "admin"],
        "dba": ["public", "database:read"],
        "operator": ["public", "runtime:read"],
    }.get(user_role, ["public"])
    task = CodeAgentTask(
        session_id=session.id,
        requested_by=requested_by,
        topic="in-process workflow",
        agent_name=agent_name,
        tenant_id=tenant_id,
        permission_tags=list(permission_tags if permission_tags is not None else default_tags),
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return ToolPolicyGateway(db=db), task


def _route_after_planner(state: CodeAgentState) -> str:
    status = state.get("workflow_status")
    if status == "direct_answer_ready":
        return "direct_llm"
    if status in {"plan_step_ready", "plan_revised"}:
        return "executor_react"
    if status == "answer_generated":
        return "complete"
    if status == "human_confirm_required":
        return "human_confirm_required"
    return "blocked"


def route_after_context_evaluator(state: Mapping[str, object]) -> str:
    if state.get("context_quality") in {"low", "none"}:
        return "web_search"
    return "planner"


def _route_after_context_evaluator(state: CodeAgentState) -> str:
    return route_after_context_evaluator(state)


def route_after_web_search(state: Mapping[str, object]) -> str:
    return "planner" if _web_search_is_sufficient(state) else "runtime_exploration"


def _route_after_web_search(state: CodeAgentState) -> str:
    return route_after_web_search(state)


def _route_after_executor_react(state: CodeAgentState) -> str:
    if state.get("retrieval_quality") and not state.get("context_quality"):
        return "context_evaluator"
    return "planner"


def _web_search_is_sufficient(state: Mapping[str, object]) -> bool:
    quality = state.get("web_search_quality") if isinstance(state.get("web_search_quality"), dict) else {}
    return quality.get("status") == "sufficient" or _bounded_score(quality.get("max_score")) >= WEB_CONTEXT_THRESHOLD


def _instrumented_node(
    node_name: str,
    handler: Callable[[CodeAgentState], CodeAgentState],
) -> Callable[[CodeAgentState], CodeAgentState]:
    def wrapped(state: CodeAgentState) -> CodeAgentState:
        started_at = time.perf_counter()
        status_value = "success"
        try:
            return handler(state)
        except Exception:
            status_value = "error"
            raise
        finally:
            record_agent_node_duration(node_name, status_value, time.perf_counter() - started_at)

    return wrapped


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _workflow_event(
    *,
    sequence: int,
    event: str,
    stage: str,
    message: str,
    **payload: object,
) -> dict[str, object]:
    return {
        "event": event,
        "sequence": sequence,
        "stage": stage,
        "message": message,
        "timestamp": _utc_timestamp(),
        **payload,
    }


def _agents_for_route(route_type: str) -> list[str]:
    if route_type == "direct_llm":
        return ["planner", "direct_llm"]
    return ["planner", "executor"]


def _completed_result_payload(
    *,
    topic: str,
    requested_by: str,
    state: CodeAgentState,
    active_agent_payload: dict[str, object],
) -> dict[str, object]:
    review_result = state.get("review_result", {})
    route_type = str(state.get("route_type") or "plan_executor")
    return {
        "topic": topic,
        "requested_by": requested_by,
        "agent": state.get("agent", active_agent_payload),
        "status": state.get("workflow_status", "answer_generated"),
        "risk_level": state.get("risk_level", "low"),
        "confidence": state.get("confidence", 0.0),
        "intent": state.get("intent"),
        "route_type": route_type,
        "route_reason": state.get("route_reason"),
        "retrieval_scopes": state.get("retrieval_scopes", []),
        "executable_tools": state.get("executable_tools", []),
        "human_review_required": state.get("human_review_required", False),
        "plan": state.get("plan", state.get("task_plan", [])),
        "task_plan": state.get("task_plan", []),
        "executor_reports": state.get("executor_reports", []),
        "planner_decision": state.get("planner_decision", {}),
        "react_trace": state.get("react_trace", []),
        "findings": review_result.get("findings", []),
        "tool_results": state.get("tool_results", []),
        "mcp_tool_calls": state.get("mcp_tool_calls", []),
        "review": review_result,
        "final_report": state.get("final_answer", ""),
        "research_evidence": state.get("research_evidence", []),
        "research_rounds": state.get("research_rounds", 0 if route_type == "direct_llm" else 1),
        "evidence_score": state.get("evidence_score", 0.0),
        "gaps": state.get("gaps", []),
        "conflicts": state.get("conflicts", []),
        "retrieval_quality": state.get("retrieval_quality", {}),
        "rerank_score": state.get("rerank_score", 0.0),
        "context_quality": state.get("context_quality"),
        "is_hallucination_risk": state.get("is_hallucination_risk", False),
        "search_source": state.get("search_source"),
        "web_search_results": state.get("web_search_results", []),
        "web_search_quality": state.get("web_search_quality", {}),
        "refusal_response": state.get("refusal_response", {}),
        "agents": _agents_for_route(route_type),
    }


def stream_codeagent_workflow_events(
    topic: str,
    requested_by: str,
    agent_name: str | None = None,
    user_role: str = "admin",
    tool_gateway: ToolPolicyGateway | None = None,
    task_id: str | None = None,
    session_id: str | None = None,
    tenant_id: str = DEFAULT_TENANT_ID,
    permission_tags: list[str] | None = None,
) -> Iterator[dict[str, object]]:
    sequence = 1

    def emit(event: str, stage: str, message: str, **payload: object) -> dict[str, object]:
        nonlocal sequence
        item = _workflow_event(sequence=sequence, event=event, stage=stage, message=message, **payload)
        sequence += 1
        return item

    active_agent = get_agent_profile(agent_name)
    active_agent_payload = serialize_agent_profile(active_agent)
    if tool_gateway is None:
        tool_gateway, ephemeral_task = _ephemeral_gateway_context(
            requested_by=requested_by,
            agent_name=active_agent.name,
            tenant_id=tenant_id,
            permission_tags=permission_tags,
            user_role=user_role,
        )
        task_id = ephemeral_task.id
        session_id = ephemeral_task.session_id
        permission_tags = list(ephemeral_task.permission_tags)
    if not task_id or not session_id:
        raise ValueError("Persisted task_id and session_id are required with an injected gateway.")
    state: CodeAgentState = {
        "user_query": topic,
        "requested_by": requested_by,
        "user_role": user_role,
        "agent_name": active_agent.name,
        "task_id": task_id,
        "session_id": session_id,
        "tenant_id": tenant_id,
        "permission_tags": list(permission_tags or []),
        "tool_gateway": tool_gateway,
    }
    context_event_emitted = False
    evidence_warning_emitted = False
    try:
        yield emit(
            "workflow_started",
            "workflow",
            "CodeAgent workflow started.",
            query=topic,
            agent=active_agent_payload,
        )

        state.update(planner_node(state))
        route_type = str(state.get("route_type") or "plan_executor")
        intent_payload = {
            "intent": state.get("intent"),
            "route_type": route_type,
            "normalized_query": state.get("normalized_query"),
            "risk_level": state.get("risk_level"),
            "confidence": state.get("confidence"),
            "agent": state.get("agent", {}),
            "retrieval_scopes": state.get("retrieval_scopes", []),
            "executable_tools": state.get("executable_tools", []),
            "human_review_required": state.get("human_review_required", False),
            "route_reason": state.get("route_reason"),
            "reason": state.get("intent_reason", []),
            "plan": state.get("plan", state.get("task_plan", [])),
        }
        yield emit(
            "intent_routed",
            "planner",
            "Intent routed to Direct LLM or Plan-to-Executor.",
            **intent_payload,
        )
        yield emit(
            "intent_recognized",
            "planner",
            "Intent recognized and task plan created.",
            **intent_payload,
        )

        if route_type == "direct_llm":
            state.update(direct_llm_node(state))
            final_answer = state.get("final_answer", "")
            yield emit(
                "answer_generated",
                "answer",
                "General knowledge answer generated.",
                answer_preview=final_answer[:500],
                final_answer=final_answer,
            )
            yield emit(
                "completed",
                "workflow",
                "CodeAgent workflow completed.",
                result=_completed_result_payload(
                    topic=topic,
                    requested_by=requested_by,
                    state=state,
                    active_agent_payload=active_agent_payload,
                ),
            )
            return

        yield emit(
            "plan_created",
            "planner",
            "Planner created the Plan-to-Executor task plan.",
            plan=state.get("plan", []),
            task_plan=state.get("task_plan", []),
        )

        while state.get("workflow_status") in {"plan_step_ready", "plan_revised"}:
            step = current_plan_step(state)
            if not step:
                break
            yield emit(
                "plan_step_started",
                "executor",
                f"Executor started plan step: {step.get('title')}.",
                step=step,
            )
            before_trace_count = len(state.get("react_trace", []))
            before_report_count = len(state.get("executor_reports", []))
            state.update(executor_react_node(state))
            new_trace = list(state.get("react_trace", []))[before_trace_count:]
            for trace in new_trace:
                action = dict(trace.get("action") or {})
                observation = dict(trace.get("observation") or {})
                yield emit(
                    "react_thought_recorded",
                    "executor",
                    "Executor recorded a Thought summary.",
                    step_id=step.get("id"),
                    thought_summary=trace.get("thought_summary"),
                )
                yield emit(
                    "react_action_started",
                    "executor",
                    f"Executor selected action: {action.get('tool')}.",
                    step_id=step.get("id"),
                    action=action,
                )
                yield emit(
                    "mcp_tool_call_started",
                    "mcp_tool_calling",
                    f"MCP tool planned or started: {action.get('tool')}.",
                    tool=action.get("tool"),
                    payload=action.get("args", {}),
                )
                yield emit(
                    "react_observation_received",
                    "executor",
                    f"Executor received observation: {observation.get('tool_name')}.",
                    step_id=step.get("id"),
                    observation=observation,
                )
                yield emit(
                    "mcp_tool_call_completed",
                    "mcp_tool_calling",
                    f"MCP tool finished: {observation.get('tool_name')}.",
                    tool=observation.get("tool_name"),
                    status=observation.get("status"),
                    payload=observation.get("payload", {}),
                    result=observation.get("result", {}),
                    trace=observation,
                )

            for report in list(state.get("executor_reports", []))[before_report_count:]:
                yield emit(
                    "executor_reported",
                    "executor",
                    f"Executor reported {report.get('status')} for {report.get('step_id')}.",
                    report=report,
                )
                for result in report.get("tool_results", []):
                    yield emit(
                        "tool_call_started",
                        "tool_calling",
                        f"Tool planned or started: {result.get('tool')}.",
                        tool=result.get("tool"),
                        permission_action=result.get("permission_action"),
                        permission_reason=result.get("permission_reason"),
                        requires_human_confirm=result.get("requires_human_confirm"),
                    )
                    yield emit(
                        "tool_call_completed",
                        "tool_calling",
                        f"Tool finished: {result.get('tool')}.",
                        tool=result.get("tool"),
                        status=result.get("status"),
                        risk_level=result.get("risk_level"),
                        permission_action=result.get("permission_action"),
                        requires_human_confirm=result.get("requires_human_confirm"),
                        result=result.get("result"),
                    )

            if state.get("retrieval_quality") and not context_event_emitted:
                retrieved_context = state.get("retrieved_context", [])
                yield emit(
                    "context_retrieved",
                    "retrieval",
                    "Repository and documentation context retrieved.",
                    hit_count=len(retrieved_context),
                    citations=[item.get("citation") for item in retrieved_context[:6]],
                    research_rounds=state.get("research_rounds", 1),
                    evidence_count=len(state.get("research_evidence", [])),
                    evidence_score=state.get("evidence_score", 0.0),
                    retrieval_quality=state.get("retrieval_quality", {}),
                    gaps=state.get("gaps", []),
                    conflicts=state.get("conflicts", []),
                )
                context_event_emitted = True

            planner_already_ran = False
            if state.get("retrieval_quality") and not state.get("context_quality"):
                state.update(context_evaluator_node(state))
                yield emit(
                    "context_evaluated",
                    "context_evaluator",
                    "Context Evaluator scored internal RAG and selected the next evidence source.",
                    rerank_score=state.get("rerank_score", 0.0),
                    context_quality=state.get("context_quality"),
                    is_hallucination_risk=state.get("is_hallucination_risk", False),
                    search_source=state.get("search_source"),
                    retrieval_quality=state.get("retrieval_quality", {}),
                )
                if (
                    state.get("retrieval_quality", {}).get("status") == "insufficient"
                    and not evidence_warning_emitted
                ):
                    yield emit(
                        "evidence_insufficient",
                        "retrieval_gate",
                        "DeepResearch evidence is insufficient; trying web search before runtime tools.",
                        research_rounds=state.get("research_rounds", 1),
                        evidence_score=state.get("evidence_score", 0.0),
                        rerank_score=state.get("rerank_score", 0.0),
                        context_quality=state.get("context_quality"),
                        search_source=state.get("search_source"),
                        retrieval_quality=state.get("retrieval_quality", {}),
                        gaps=state.get("gaps", []),
                        conflicts=state.get("conflicts", []),
                    )
                    evidence_warning_emitted = True
                if route_after_context_evaluator(state) == "web_search":
                    query = _web_search_query_for_state(state)
                    yield emit(
                        "web_search_started",
                        "web_search",
                        "Web Search Node is searching external technical knowledge.",
                        query=query,
                    )
                    state.update(web_search_node(state))
                    yield emit(
                        "web_search_completed",
                        "web_search",
                        "Web Search Node finished external technical search.",
                        web_search_quality=state.get("web_search_quality", {}),
                        result_count=len(state.get("web_search_results", [])),
                        search_source=state.get("search_source"),
                    )
                    if route_after_web_search(state) == "runtime_exploration":
                        state.update(runtime_exploration_node(state))
                        yield emit(
                            "runtime_exploration_started",
                            "runtime_tools",
                            "Web search was insufficient; Runtime Exploration Node activated MCP source/log tools.",
                            search_source=state.get("search_source"),
                            plan=state.get("plan", []),
                        )
                        continue
                state.update(planner_node(state))
                planner_already_ran = True

            if not planner_already_ran:
                state.update(planner_node(state))
            if (
                state.get("retrieval_quality", {}).get("status") == "insufficient"
                and not evidence_warning_emitted
            ):
                yield emit(
                    "evidence_insufficient",
                    "retrieval_gate",
                    "DeepResearch evidence is insufficient; returning a low-confidence answer with disclosed gaps.",
                    research_rounds=state.get("research_rounds", 1),
                    evidence_score=state.get("evidence_score", 0.0),
                    retrieval_quality=state.get("retrieval_quality", {}),
                    gaps=state.get("gaps", []),
                    conflicts=state.get("conflicts", []),
                    planner_decision=state.get("planner_decision", {}),
                )
                evidence_warning_emitted = True
            if state.get("workflow_status") == "retrieval_blocked":
                yield emit(
                    "failed",
                    "retrieval_gate",
                    "DeepResearch evidence quality gate blocked answer generation.",
                    research_rounds=state.get("research_rounds", 1),
                    evidence_score=state.get("evidence_score", 0.0),
                    retrieval_quality=state.get("retrieval_quality", {}),
                    gaps=state.get("gaps", []),
                    conflicts=state.get("conflicts", []),
                )
                return
            if state.get("workflow_status") == "human_confirm_required":
                yield emit(
                    "human_confirm_required",
                    "planner",
                    "Planner paused because Executor reached an ask-gated tool.",
                    planner_decision=state.get("planner_decision", {}),
                    executor_reports=state.get("executor_reports", []),
                )
                return
            if state.get("workflow_status") == "execution_blocked":
                yield emit(
                    "failed",
                    "planner",
                    "Planner blocked after Executor failed the current PlanStep.",
                    planner_decision=state.get("planner_decision", {}),
                    executor_reports=state.get("executor_reports", []),
                )
                return

        yield emit(
            "plan_completed",
            "planner",
            "Planner accepted all Executor reports.",
            planner_decision=state.get("planner_decision", {}),
            executor_reports=state.get("executor_reports", []),
        )
        yield emit(
            "risk_reviewed",
            "reflection",
            "Reflection review completed.",
            risk_level=state.get("risk_level"),
            confidence=state.get("confidence"),
            review=state.get("review_result", {}),
        )

        final_answer = state.get("final_answer", "")
        yield emit(
            "answer_generated",
            "answer",
            "Final engineering answer generated.",
            answer_preview=final_answer[:500],
            final_answer=final_answer,
        )
        yield emit(
            "completed",
            "workflow",
            "CodeAgent workflow completed.",
            result=_completed_result_payload(
                topic=topic,
                requested_by=requested_by,
                state=state,
                active_agent_payload=active_agent_payload,
            ),
        )
    except Exception as exc:
        yield emit("failed", "workflow", "CodeAgent workflow failed.", error=str(exc))


@lru_cache(maxsize=1)
def build_codeagent_graph():
    graph_builder = StateGraph(CodeAgentState)
    graph_builder.add_node("planner", _instrumented_node("planner", planner_node))
    graph_builder.add_node("direct_llm", _instrumented_node("direct_llm", direct_llm_node))
    graph_builder.add_node("executor_react", _instrumented_node("executor_react", executor_react_node))
    graph_builder.add_node("context_evaluator", _instrumented_node("context_evaluator", context_evaluator_node))
    graph_builder.add_node("web_search", _instrumented_node("web_search", web_search_node))
    graph_builder.add_node(
        "runtime_exploration",
        _instrumented_node("runtime_exploration", runtime_exploration_node),
    )
    graph_builder.add_edge(START, "planner")
    graph_builder.add_conditional_edges(
        "planner",
        _route_after_planner,
        {
            "direct_llm": "direct_llm",
            "executor_react": "executor_react",
            "complete": END,
            "blocked": END,
            "human_confirm_required": END,
        },
    )
    graph_builder.add_edge("direct_llm", END)
    graph_builder.add_conditional_edges(
        "executor_react",
        _route_after_executor_react,
        {
            "context_evaluator": "context_evaluator",
            "planner": "planner",
        },
    )
    graph_builder.add_conditional_edges(
        "context_evaluator",
        _route_after_context_evaluator,
        {
            "planner": "planner",
            "web_search": "web_search",
        },
    )
    graph_builder.add_conditional_edges(
        "web_search",
        _route_after_web_search,
        {
            "planner": "planner",
            "runtime_exploration": "runtime_exploration",
        },
    )
    graph_builder.add_edge("runtime_exploration", "executor_react")
    return graph_builder.compile()


def run_codeagent_workflow(
    topic: str,
    requested_by: str,
    agent_name: str | None = None,
    user_role: str = "admin",
    tool_gateway: ToolPolicyGateway | None = None,
    task_id: str | None = None,
    session_id: str | None = None,
    tenant_id: str = DEFAULT_TENANT_ID,
    permission_tags: list[str] | None = None,
) -> dict[str, object]:
    active_agent = get_agent_profile(agent_name)
    if tool_gateway is None:
        tool_gateway, ephemeral_task = _ephemeral_gateway_context(
            requested_by=requested_by,
            agent_name=active_agent.name,
            tenant_id=tenant_id,
            permission_tags=permission_tags,
            user_role=user_role,
        )
        task_id = ephemeral_task.id
        session_id = ephemeral_task.session_id
        permission_tags = list(ephemeral_task.permission_tags)
    if not task_id or not session_id:
        raise ValueError("Persisted task_id and session_id are required with an injected gateway.")
    final_state = build_codeagent_graph().invoke(
        {
            "user_query": topic,
            "requested_by": requested_by,
            "user_role": user_role,
            "agent_name": active_agent.name,
            "task_id": task_id,
            "session_id": session_id,
            "tenant_id": tenant_id,
            "permission_tags": list(permission_tags or []),
            "tool_gateway": tool_gateway,
        }
    )
    review_result = final_state.get("review_result", {})
    route_type = str(final_state.get("route_type") or "plan_executor")
    agents = _agents_for_route(route_type)
    return {
        "topic": topic,
        "requested_by": requested_by,
        "agent": final_state.get("agent", serialize_agent_profile(active_agent)),
        "status": final_state.get("workflow_status", "answer_generated"),
        "risk_level": final_state.get("risk_level", "low"),
        "confidence": final_state.get("confidence", 0.0),
        "intent": final_state.get("intent"),
        "route_type": route_type,
        "route_reason": final_state.get("route_reason"),
        "retrieval_scopes": final_state.get("retrieval_scopes", []),
        "executable_tools": final_state.get("executable_tools", []),
        "human_review_required": final_state.get("human_review_required", False),
        "plan": final_state.get("plan", final_state.get("task_plan", [])),
        "task_plan": final_state.get("task_plan", []),
        "executor_reports": final_state.get("executor_reports", []),
        "planner_decision": final_state.get("planner_decision", {}),
        "findings": review_result.get("findings", []),
        "tool_results": final_state.get("tool_results", []),
        "mcp_tool_calls": final_state.get("mcp_tool_calls", []),
        "react_trace": final_state.get("react_trace", []),
        "review": review_result,
        "final_report": final_state.get("final_answer", ""),
        "research_evidence": final_state.get("research_evidence", []),
        "research_rounds": final_state.get("research_rounds", 1),
        "evidence_score": final_state.get("evidence_score", 0.0),
        "gaps": final_state.get("gaps", []),
        "conflicts": final_state.get("conflicts", []),
        "retrieval_quality": final_state.get("retrieval_quality", {}),
        "rerank_score": final_state.get("rerank_score", 0.0),
        "context_quality": final_state.get("context_quality"),
        "is_hallucination_risk": final_state.get("is_hallucination_risk", False),
        "search_source": final_state.get("search_source"),
        "web_search_results": final_state.get("web_search_results", []),
        "web_search_quality": final_state.get("web_search_quality", {}),
        "refusal_response": final_state.get("refusal_response", {}),
        "agents": agents,
    }
