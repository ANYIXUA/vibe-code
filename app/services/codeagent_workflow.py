from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from functools import lru_cache
from typing import Callable, Iterator, TypedDict

from langgraph.graph import END, START, StateGraph

from app.core.observability import (
    record_agent_node_duration,
    record_answer_citation_ratio,
    record_retrieval_results,
    record_tool_call,
)
from app.services.codeagent_intent import classify_codeagent_intent
from app.services.codeagent_mcp_client import call_codeagent_mcp_tool
from app.services.codeagent_mcp_tools import (
    AGENT_CORE_SYSTEM_PROMPT,
    mcp_tool_result_to_dict,
)
from app.services.codeagent_plan_executor import (
    create_initial_plan,
    current_plan_step,
    evaluate_planner_decision,
    executor_react_step,
)
from app.services.codeagent_rbac import load_rbac_policy, resolve_role_tool_access
from app.services.codeagent_tools import get_tool_spec
from app.services.opencode_agent_config import (
    evaluate_tool_permission,
    get_agent_profile,
    serialize_agent_profile,
)
from app.services.qwen_client import QwenClientError, get_qwen_client


ToolAuditCallback = Callable[[dict[str, object]], None]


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
    code_refs: list[dict[str, object]]
    tool_results: list[dict[str, object]]
    mcp_tool_calls: list[dict[str, object]]
    plan: list[dict[str, object]]
    current_step_index: int
    executor_reports: list[dict[str, object]]
    planner_decision: dict[str, object]
    react_trace: list[dict[str, object]]
    next_mcp_tool: dict[str, object] | None
    mcp_iterations: int
    max_mcp_iterations: int
    agent_core_status: str
    agent_system_prompt: str
    review_result: dict[str, object]
    final_answer: str
    workflow_status: str


def _legacy_planner_node_unused(state: CodeAgentState) -> CodeAgentState:
    # planner 负责意图、风险和 Agent Profile 的第一轮决策。
    query = state["user_query"]
    intent_result = classify_codeagent_intent(query)
    agent = get_agent_profile(state.get("agent_name"))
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
        "intent_reason": intent_result.reason,
        "human_review_required": intent_result.human_review_required,
        "tool_policies": intent_result.tool_policies,
        "task_plan": [
            f"Run as agent={agent.name}.",
            (
                f"Classify intent as {intent_result.intent}, risk={intent_result.risk_level}, "
                f"confidence={intent_result.confidence:.2f}."
            ),
            f"Retrieve scopes: {', '.join(intent_result.retrieval_scopes) or 'none'}.",
            "Analyze code structure and local call graph.",
            f"Plan executable tools: {', '.join(intent_result.executable_tools) or 'none'}.",
            "Review evidence and produce a cited engineering answer.",
        ],
        "workflow_status": "task_planned",
    }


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
        "mcp_iterations": int(state.get("mcp_iterations", 0)),
        "max_mcp_iterations": int(state.get("max_mcp_iterations", 4)),
        "next_mcp_tool": None,
        "agent_core_status": "routed",
        "agent_system_prompt": AGENT_CORE_SYSTEM_PROMPT,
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
        working_state: CodeAgentState = dict(state)
        working_state.update(reviewer_node(working_state))
        working_state.update(writer_node(working_state))
        working_state["planner_decision"] = decision
        return working_state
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
        "final_answer": _generate_direct_qwen_answer(state),
        "workflow_status": "answer_generated",
    }


def _index_for_step(plan: list[dict[str, object]], step_id: str) -> int:
    for index, step in enumerate(plan):
        if step.get("id") == step_id:
            return index
    return 0


def context_retrieval_node(state: CodeAgentState) -> CodeAgentState:
    query = state["user_query"]
    scopes = state.get("retrieval_scopes") or classify_codeagent_intent(query).retrieval_scopes
    if state.get("intent") == "general_knowledge" and not scopes:
        record_retrieval_results([])
        return {
            "retrieved_context": [],
            "research_evidence": [],
            "research_rounds": 0,
            "evidence_score": 0.0,
            "gaps": [],
            "conflicts": [],
            "retrieval_quality": {
                "status": "not_required",
                "reason": "general_knowledge_direct_answer",
                "evidence_count": 0,
                "citation_count": 0,
                "average_confidence": 0.0,
            },
            "workflow_status": "direct_answer_ready",
        }
    mcp_payload = {
        "user_query": query,
        "intent": state.get("intent"),
        "normalized_query": state.get("normalized_query"),
        "retrieval_scopes": list(scopes),
        "task_plan": list(state.get("task_plan", [])),
    }
    started_at = time.perf_counter()
    mcp_result = call_codeagent_mcp_tool("deepresearch_retrieval", mcp_payload)
    duration_ms = int((time.perf_counter() - started_at) * 1000)
    record_tool_call("deepresearch_retrieval", mcp_result.status, "low", max(duration_ms, 0) / 1000)
    trace = mcp_tool_result_to_dict(mcp_result)
    trace.update(
        {
            "iteration": len(state.get("mcp_tool_calls", [])) + 1,
            "duration_ms": duration_ms,
            "timestamp": _utc_timestamp(),
        }
    )

    result = mcp_result.result
    if mcp_result.status != "success":
        result = {
            "retrieved_context": [],
            "research_evidence": [],
            "research_rounds": 1,
            "evidence_score": 0.0,
            "gaps": [str(mcp_result.result.get("summary") or "MCP retrieval failed.")],
            "conflicts": [],
            "retrieval_quality": {
                "status": "insufficient",
                "reason": "mcp_retrieval_failed",
                "evidence_count": 0,
                "citation_count": 0,
                "average_confidence": 0.0,
            },
        }
    context = list(result.get("retrieved_context", []))
    retrieval_quality = dict(result.get("retrieval_quality", {}))
    workflow_status = (
        "context_retrieved"
        if retrieval_quality.get("status") == "sufficient"
        else "retrieval_blocked"
    )
    record_retrieval_results(context)
    return {
        "retrieved_context": context,
        "research_evidence": list(result.get("research_evidence", [])),
        "research_rounds": int(result.get("research_rounds", 1)),
        "evidence_score": float(result.get("evidence_score", 0.0)),
        "gaps": list(result.get("gaps", [])),
        "conflicts": list(result.get("conflicts", [])),
        "retrieval_quality": retrieval_quality,
        "mcp_tool_calls": list(state.get("mcp_tool_calls", [])) + [trace],
        "workflow_status": workflow_status,
    }


def _retrieval_quality_is_sufficient(state: CodeAgentState) -> bool:
    return state.get("retrieval_quality", {}).get("status") == "sufficient"


def _retrieval_quality_is_not_required(state: CodeAgentState) -> bool:
    return state.get("retrieval_quality", {}).get("status") == "not_required"


def _route_after_retrieval(state: CodeAgentState) -> str:
    if _retrieval_quality_is_not_required(state):
        return "direct_answer"
    return "continue" if _retrieval_quality_is_sufficient(state) else "blocked"


def code_analyst_node(state: CodeAgentState) -> CodeAgentState:
    query = state["user_query"]
    mcp_traces: list[dict[str, object]] = []

    symbol_started_at = time.perf_counter()
    symbol_result = call_codeagent_mcp_tool("code_symbol_search", {"query": query, "top_k": 6})
    symbol_duration_ms = int((time.perf_counter() - symbol_started_at) * 1000)
    record_tool_call("code_symbol_search", symbol_result.status, "low", max(symbol_duration_ms, 0) / 1000)
    symbol_trace = mcp_tool_result_to_dict(symbol_result)
    symbol_trace.update(
        {
            "iteration": len(state.get("mcp_tool_calls", [])) + 1,
            "duration_ms": symbol_duration_ms,
            "timestamp": _utc_timestamp(),
        }
    )
    mcp_traces.append(symbol_trace)

    graph_started_at = time.perf_counter()
    graph_result = call_codeagent_mcp_tool("call_graph_query", {"query": query, "top_k": 2, "max_related": 8})
    graph_duration_ms = int((time.perf_counter() - graph_started_at) * 1000)
    record_tool_call("call_graph_query", graph_result.status, "low", max(graph_duration_ms, 0) / 1000)
    graph_trace = mcp_tool_result_to_dict(graph_result)
    graph_trace.update(
        {
            "iteration": len(state.get("mcp_tool_calls", [])) + 2,
            "duration_ms": graph_duration_ms,
            "timestamp": _utc_timestamp(),
        }
    )
    mcp_traces.append(graph_trace)

    symbol_hits = list(symbol_result.result.get("symbols", [])) if symbol_result.status == "success" else []
    call_graph = dict(graph_result.result.get("graph") or {}) if graph_result.status == "success" else {}
    code_refs: list[dict[str, object]] = []

    for item in state.get("retrieved_context", []):
        if item.get("source_type") == "code_repo":
            code_refs.append(
                {
                    "path": item.get("path"),
                    "symbol": item.get("symbol") or item.get("title"),
                    "citation": item.get("citation"),
                    "reason": item.get("match_reason"),
                }
            )
    for symbol in symbol_hits:
        if len(code_refs) >= 8:
            break
        code_refs.append(
            {
                "path": symbol.get("path"),
                "symbol": symbol.get("qualified_name"),
                "citation": symbol.get("citation"),
                "reason": symbol.get("match_reason"),
            }
        )

    findings = [
        f"Retrieved {len(state.get('retrieved_context', []))} context chunks.",
        f"Matched {len(symbol_hits)} code symbols.",
        f"Call graph contains {len(call_graph.get('nodes', []))} nodes and {len(call_graph.get('edges', []))} edges.",
    ]
    return {
        "code_refs": code_refs,
        "review_result": {"findings": findings},
        "mcp_tool_calls": list(state.get("mcp_tool_calls", [])) + mcp_traces,
        "workflow_status": "code_analyzed",
    }


def _permission_for_started_event(agent_name: str, tool_name: str, user_role: str = "admin") -> tuple[str, bool, str]:
    spec = get_tool_spec(tool_name)
    if spec is None:
        return "deny", False, "Tool is not registered in Tool Registry."
    permission = resolve_role_tool_access(load_rbac_policy(), user_role, get_agent_profile(agent_name), tool_name)
    return permission.action, permission.requires_human_confirm, permission.reason


def _mcp_payload_for_executable_tool(tool_name: str, query: str, intent_result) -> dict[str, object]:
    entities = dict(getattr(intent_result, "entities", {}) or {})
    if tool_name == "error_code_query":
        return {"error_code": entities.get("status_code") or "422"}
    if tool_name == "log_query":
        return {
            "trace_id": entities.get("trace_id"),
            "keyword": query,
            "api_path": entities.get("api_path"),
            "limit": 5,
        }
    if tool_name == "ticket_query":
        return {"keyword": query, "limit": 3}
    if tool_name == "api_doc_search":
        return {"query": query, "top_k": 3}
    return {"query": query}


def tool_executor_node(state: CodeAgentState) -> CodeAgentState:
    # 注册表决定“能不能见到工具”，Agent Profile 决定“allow/ask/deny”。
    query = state["user_query"]
    intent_result = classify_codeagent_intent(query)
    agent = get_agent_profile(state.get("agent_name"))
    tool_results: list[dict[str, object]] = []

    for tool_name in intent_result.executable_tools:
        started_at = time.perf_counter()
        spec = get_tool_spec(tool_name)
        intent_policy = intent_result.tool_policies.get(tool_name, {})
        permission = resolve_role_tool_access(
            load_rbac_policy(),
            str(state.get("user_role") or "admin"),
            agent,
            tool_name,
        )
        result_payload: dict[str, object] | None = None
        tool_payload: dict[str, object] = {}
        status_value = "planned"
        permission_action = permission.action
        permission_reason = permission.reason
        requires_human_confirm = permission.requires_human_confirm

        if spec is None:
            status_value = "permission_denied"
            permission_action = "deny"
            permission_reason = "Tool is not registered in Tool Registry."
            requires_human_confirm = False
            result_payload = {
                "status": status_value,
                "summary": permission_reason,
                "data": {"agent": agent.name, "tool": tool_name},
            }
        elif permission.action == "deny":
            status_value = "permission_denied"
            result_payload = {
                "status": status_value,
                "summary": permission.reason,
                "data": {"agent": agent.name, "tool": tool_name},
            }
        elif permission.action == "ask":
            status_value = "requires_human_confirm"
        elif tool_name == "readonly_sql_query":
            status_value = "requires_human_confirm"
            requires_human_confirm = True
        else:
            tool_payload = _mcp_payload_for_executable_tool(tool_name, query, intent_result)
            mcp_result = call_codeagent_mcp_tool(tool_name, tool_payload)
            result_payload = mcp_result.result
            status_value = mcp_result.status

        duration_ms = int((time.perf_counter() - started_at) * 1000)
        risk_level = str(intent_policy.get("risk_level") or (spec.risk_level if spec else "medium"))
        record_tool_call(tool_name, status_value, risk_level, max(duration_ms, 0) / 1000)
        tool_results.append(
            {
                "tool": tool_name,
                "status": status_value,
                "risk_level": risk_level,
                "permission_action": permission_action,
                "permission_reason": permission_reason,
                "requires_human_confirm": requires_human_confirm,
                "intent_policy": intent_policy,
                "payload": tool_payload,
                "duration_ms": duration_ms,
                "result": result_payload,
            }
        )

    return {"tool_results": tool_results, "workflow_status": "tool_execution_planned"}


def reviewer_node(state: CodeAgentState) -> CodeAgentState:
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
    has_conflicts = bool(state.get("conflicts", []))
    risk_level = (
        "medium"
        if has_sensitive_tool or tool_failed or retrieval_insufficient or has_conflicts
        else state.get("risk_level", "low")
    )
    confidence = (
        0.68
        if tool_failed
        else (0.62 if retrieval_insufficient or has_conflicts else (0.72 if has_sensitive_tool else 0.80))
    )
    review_result = state.get("review_result", {})
    review_result.update(
        {
            "risk_level": risk_level,
            "confidence": confidence,
            "need_human_confirm": need_human_confirm,
            "retrieval_quality": retrieval_quality,
            "gaps": state.get("gaps", []),
            "conflicts": state.get("conflicts", []),
            "checks": [
                "Answer must be grounded in retrieved context or tool results.",
                "Tool failures must be disclosed.",
                "Tools marked ask require human confirmation; tools marked deny stay blocked.",
                "DeepResearch retrieval quality must be disclosed when evidence is insufficient.",
                "Conflicting evidence must be separated instead of merged into one conclusion.",
            ],
        }
    )
    return {"risk_level": risk_level, "confidence": confidence, "review_result": review_result, "workflow_status": "result_reviewed"}


def writer_node(state: CodeAgentState) -> CodeAgentState:
    if _retrieval_quality_is_not_required(state):
        return {"final_answer": _generate_direct_qwen_answer(state), "workflow_status": "answer_generated"}

    query = state["user_query"]
    lines = [
        f"# CodeAgent Analysis Report: {query}",
        "",
        f"Requested by: {state.get('requested_by', 'unknown')}",
        f"Intent: {state.get('intent', 'unknown')}",
        f"Risk: {state.get('risk_level', 'low')}",
        f"Confidence: {state.get('confidence', 0.0):.2f}",
        f"Route reason: {state.get('route_reason', '')}",
        "",
        "## Plan",
    ]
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
    lines.extend(["", "## Code References"])
    for item in state.get("code_refs", []):
        lines.append(f"- {item.get('citation')}: {item.get('symbol')}")
    lines.extend(["", "## Tool Results"])
    for item in state.get("tool_results", []):
        result = item.get("result") or {}
        summary = result.get("summary", "") if isinstance(result, dict) else ""
        lines.append(f"- {item.get('tool')}: {item.get('status')} {summary}")
    lines.extend(["", "## Review"])
    for item in state.get("review_result", {}).get("checks", []):
        lines.append(f"- {item}")

    total_refs = len(state.get("retrieved_context", [])) + len(state.get("code_refs", []))
    cited_refs = len(re.findall(r":\d+", "\n".join(lines)))
    record_answer_citation_ratio(cited_refs, max(1, total_refs))
    fallback = "\n".join(lines)
    return {"final_answer": _generate_qwen_answer(state, fallback), "workflow_status": "answer_generated"}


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


def _generate_qwen_answer(state: CodeAgentState, fallback_answer: str) -> str:
    client = get_qwen_client()
    if not client.feature_enabled("qwen_enable_writer"):
        return fallback_answer
    try:
        result = client.chat(
            messages=[
                {"role": "system", "content": "You are CodeAgent Writer. Answer using only provided evidence."},
                {"role": "user", "content": f"Evidence: {state}\n\nFallback: {fallback_answer}"},
            ],
            temperature=0.2,
        )
        return result.content
    except QwenClientError:
        return fallback_answer


def execute_mcp_tool_node(state: CodeAgentState) -> CodeAgentState:
    tool_call = state.get("next_mcp_tool") or {}
    tool_name = str(tool_call.get("name") or "")
    payload = dict(tool_call.get("payload") or {})
    if not tool_name:
        return {"next_mcp_tool": None, "workflow_status": "mcp_tool_skipped"}

    started_at = time.perf_counter()
    result = call_codeagent_mcp_tool(tool_name, payload)
    duration_ms = int((time.perf_counter() - started_at) * 1000)
    risk_level = "medium" if tool_name == "fetch_latest_logs" else "low"
    record_tool_call(tool_name, result.status, risk_level, max(duration_ms, 0) / 1000)
    trace = mcp_tool_result_to_dict(result)
    trace.update(
        {
            "iteration": int(state.get("mcp_iterations", 0)) + 1,
            "duration_ms": duration_ms,
            "timestamp": _utc_timestamp(),
        }
    )
    return {
        "mcp_tool_calls": list(state.get("mcp_tool_calls", [])) + [trace],
        "mcp_iterations": int(state.get("mcp_iterations", 0)) + 1,
        "next_mcp_tool": None,
        "workflow_status": "mcp_tool_executed",
    }


def executor_react_node(state: CodeAgentState) -> CodeAgentState:
    return executor_react_step(state, call_codeagent_mcp_tool)  # type: ignore[return-value]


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


def _legacy_stream_codeagent_workflow_events_unused(
    topic: str,
    requested_by: str,
    agent_name: str | None = None,
    user_role: str = "admin",
    tool_audit_callback: ToolAuditCallback | None = None,
) -> Iterator[dict[str, object]]:
    """
    把 Agent 执行过程拆成可观察的事件流
    :param topic:
    :param requested_by:
    :param agent_name:
    :param tool_audit_callback:
    :return:
    """

    #初始化事件序号，每执行一次+1，前端可保证事件顺序
    sequence = 1

    def emit(event: str, stage: str, message: str, **payload: object) -> dict[str, object]:
        nonlocal sequence
        item = _workflow_event(sequence=sequence, event=event, stage=stage, message=message, **payload)
        sequence += 1
        return item

    #获取AgentProfile,初始化state
    active_agent = get_agent_profile(agent_name)
    state: CodeAgentState = {
        "user_query": topic,
        "requested_by": requested_by,
        "user_role": user_role,
        "agent_name": active_agent.name,
    }
    try:#发送workflow_started
        yield emit(
            "workflow_started",
            "workflow",
            "CodeAgent workflow started.",
            query=topic,
            agent=serialize_agent_profile(active_agent),
        )

        state.update(planner_node(state))
        yield emit(
            "intent_recognized",
            "intent",
            "Intent recognized and task plan created.",
            intent=state.get("intent"),
            normalized_query=state.get("normalized_query"),
            risk_level=state.get("risk_level"),
            confidence=state.get("confidence"),
            agent=state.get("agent", {}),
            retrieval_scopes=state.get("retrieval_scopes", []),
            executable_tools=state.get("executable_tools", []),
            human_review_required=state.get("human_review_required", False),
            route_reason=state.get("route_reason"),
            reason=state.get("intent_reason", []),
            plan=state.get("task_plan", []),
        )

        state.update(context_retrieval_node(state))
        retrieved_context = state.get("retrieved_context", [])
        yield emit(
            "context_retrieved",
            "retrieval",
            (
                "Project retrieval skipped for general knowledge direct answer."
                if _retrieval_quality_is_not_required(state)
                else "Repository and documentation context retrieved."
            ),
            hit_count=len(retrieved_context),
            citations=[item.get("citation") for item in retrieved_context[:6]],
            research_rounds=state.get("research_rounds", 1),
            evidence_count=len(state.get("research_evidence", [])),
            evidence_score=state.get("evidence_score", 0.0),
            retrieval_quality=state.get("retrieval_quality", {}),
            gaps=state.get("gaps", []),
            conflicts=state.get("conflicts", []),
        )
        if _retrieval_quality_is_not_required(state):
            state.update(writer_node(state))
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
                result={
                    "topic": topic,
                    "requested_by": requested_by,
                    "agent": state.get("agent", serialize_agent_profile(active_agent)),
                    "status": state.get("workflow_status", "answer_generated"),
                    "risk_level": state.get("risk_level", "low"),
                    "confidence": state.get("confidence", 0.0),
                    "intent": state.get("intent"),
                    "retrieval_scopes": state.get("retrieval_scopes", []),
                    "executable_tools": state.get("executable_tools", []),
                    "human_review_required": state.get("human_review_required", False),
                    "plan": state.get("task_plan", []),
                    "findings": [],
                    "tool_results": [],
                    "review": {},
                    "final_report": final_answer,
                    "research_evidence": state.get("research_evidence", []),
                    "research_rounds": state.get("research_rounds", 0),
                    "evidence_score": state.get("evidence_score", 0.0),
                    "gaps": state.get("gaps", []),
                    "conflicts": state.get("conflicts", []),
                    "retrieval_quality": state.get("retrieval_quality", {}),
                    "agents": ["planner", "writer"],
                },
            )
            return
        if not _retrieval_quality_is_sufficient(state):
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

        state.update(code_analyst_node(state))
        code_refs = state.get("code_refs", [])
        yield emit(
            "code_analyzed",
            "code_analysis",
            "Code symbols and local call graph analyzed.",
            code_ref_count=len(code_refs),
            findings=state.get("review_result", {}).get("findings", []),
        )

        for tool_name in state.get("executable_tools", []):
            permission_action, requires_human_confirm, permission_reason = _permission_for_started_event(
                active_agent.name,
                tool_name,
                user_role,
            )
            yield emit(
                "tool_call_started",
                "tool_calling",
                f"Tool planned or started: {tool_name}.",
                tool=tool_name,
                permission_action=permission_action,
                permission_reason=permission_reason,
                requires_human_confirm=requires_human_confirm,
            )

        state.update(tool_executor_node(state))
        for result in state.get("tool_results", []):
            if tool_audit_callback:
                tool_audit_callback(dict(result))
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

        state.update(reviewer_node(state))
        yield emit(
            "risk_reviewed",
            "reflection",
            "Reflection review completed.",
            risk_level=state.get("risk_level"),
            confidence=state.get("confidence"),
            review=state.get("review_result", {}),
        )

        state.update(writer_node(state))
        final_answer = state.get("final_answer", "")
        yield emit(
            "answer_generated",
            "answer",
            "Final engineering answer generated.",
            answer_preview=final_answer[:500],
            final_answer=final_answer,
        )

        review_result = state.get("review_result", {})
        yield emit(
            "completed",
            "workflow",
            "CodeAgent workflow completed.",
            result={
                "topic": topic,
                "requested_by": requested_by,
                "agent": state.get("agent", serialize_agent_profile(active_agent)),
                "status": state.get("workflow_status", "answer_generated"),
                "risk_level": state.get("risk_level", "low"),
                "confidence": state.get("confidence", 0.0),
                "intent": state.get("intent"),
                "retrieval_scopes": state.get("retrieval_scopes", []),
                "executable_tools": state.get("executable_tools", []),
                "human_review_required": state.get("human_review_required", False),
                "plan": state.get("task_plan", []),
                "findings": review_result.get("findings", []),
                "tool_results": state.get("tool_results", []),
                "review": review_result,
                "final_report": final_answer,
                "research_evidence": state.get("research_evidence", []),
                "research_rounds": state.get("research_rounds", 1),
                "evidence_score": state.get("evidence_score", 0.0),
                "gaps": state.get("gaps", []),
                "conflicts": state.get("conflicts", []),
                "retrieval_quality": state.get("retrieval_quality", {}),
                "agents": ["planner", "retrieval", "code_analyst", "tool_executor", "reviewer", "writer"],
            },
        )
    except Exception as exc:
        yield emit("failed", "workflow", "CodeAgent workflow failed.", error=str(exc))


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
        "agent_system_prompt": state.get("agent_system_prompt"),
        "review": review_result,
        "final_report": state.get("final_answer", ""),
        "research_evidence": state.get("research_evidence", []),
        "research_rounds": state.get("research_rounds", 0 if route_type == "direct_llm" else 1),
        "evidence_score": state.get("evidence_score", 0.0),
        "gaps": state.get("gaps", []),
        "conflicts": state.get("conflicts", []),
        "retrieval_quality": state.get("retrieval_quality", {}),
        "agents": _agents_for_route(route_type),
    }


def stream_codeagent_workflow_events(
    topic: str,
    requested_by: str,
    agent_name: str | None = None,
    user_role: str = "admin",
    tool_audit_callback: ToolAuditCallback | None = None,
) -> Iterator[dict[str, object]]:
    sequence = 1

    def emit(event: str, stage: str, message: str, **payload: object) -> dict[str, object]:
        nonlocal sequence
        item = _workflow_event(sequence=sequence, event=event, stage=stage, message=message, **payload)
        sequence += 1
        return item

    active_agent = get_agent_profile(agent_name)
    active_agent_payload = serialize_agent_profile(active_agent)
    state: CodeAgentState = {
        "user_query": topic,
        "requested_by": requested_by,
        "user_role": user_role,
        "agent_name": active_agent.name,
    }
    context_event_emitted = False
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
                    if tool_audit_callback:
                        tool_audit_callback(dict(result))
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

            state.update(planner_node(state))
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
    graph_builder.add_edge("executor_react", "planner")
    return graph_builder.compile()


def run_codeagent_workflow(
    topic: str,
    requested_by: str,
    agent_name: str | None = None,
    user_role: str = "admin",
) -> dict[str, object]:
    active_agent = get_agent_profile(agent_name)
    final_state = build_codeagent_graph().invoke(
        {
            "user_query": topic,
            "requested_by": requested_by,
            "user_role": user_role,
            "agent_name": active_agent.name,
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
        "agent_system_prompt": final_state.get("agent_system_prompt"),
        "review": review_result,
        "final_report": final_state.get("final_answer", ""),
        "research_evidence": final_state.get("research_evidence", []),
        "research_rounds": final_state.get("research_rounds", 1),
        "evidence_score": final_state.get("evidence_score", 0.0),
        "gaps": final_state.get("gaps", []),
        "conflicts": final_state.get("conflicts", []),
        "retrieval_quality": final_state.get("retrieval_quality", {}),
        "agents": agents,
    }
