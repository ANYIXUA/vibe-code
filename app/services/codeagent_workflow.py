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
from app.services.codeagent_code_index import build_call_graph, search_symbols
from app.services.codeagent_intent import classify_codeagent_intent
from app.services.codeagent_mcp_tools import (
    AGENT_CORE_SYSTEM_PROMPT,
    execute_mcp_tool,
    mcp_tool_result_to_dict,
)
from app.services.codeagent_rbac import load_rbac_policy, resolve_role_tool_access
from app.services.codeagent_tool_runtime import (
    query_api_reference,
    query_error_code,
    query_logs,
    query_tickets,
    runtime_result_to_dict,
)
from app.services.codeagent_tools import get_tool_spec
from app.services.deepresearch_retrieval import run_deepresearch_retrieval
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
    return "direct_llm" if intent == "general_knowledge" else "agent_workloop"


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
        f"Route intent={intent} to Agent Workloop, risk={risk_level}, confidence={confidence:.2f}.",
        "Use MCP tools first: search_knowledge_base, grep_search_pattern, view_source_code, fetch_latest_logs as needed.",
        f"Retrieve scopes: {', '.join(scopes) or 'none'}.",
        "Analyze code structure and local call graph.",
        f"Plan legacy governed tools: {', '.join(tools) or 'none'}.",
        "Review evidence and produce a cited engineering answer.",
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
    update = intent_router_node(state)
    update["workflow_status"] = "task_planned"
    return update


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
    result = run_deepresearch_retrieval(
        user_query=query,
        intent=state.get("intent"),
        normalized_query=state.get("normalized_query"),
        retrieval_scopes=scopes,
        task_plan=state.get("task_plan", []),
    )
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
    symbol_hits = search_symbols(query, top_k=6)
    call_graph = build_call_graph(query, top_k=2, max_related=8)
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
    return {"code_refs": code_refs, "review_result": {"findings": findings}, "workflow_status": "code_analyzed"}


def _permission_for_started_event(agent_name: str, tool_name: str, user_role: str = "admin") -> tuple[str, bool, str]:
    spec = get_tool_spec(tool_name)
    if spec is None:
        return "deny", False, "Tool is not registered in Tool Registry."
    permission = resolve_role_tool_access(load_rbac_policy(), user_role, get_agent_profile(agent_name), tool_name)
    return permission.action, permission.requires_human_confirm, permission.reason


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
        elif tool_name == "error_code_query":
            result_payload = runtime_result_to_dict(query_error_code(intent_result.entities.get("status_code") or "422"))
            status_value = str(result_payload["status"])
        elif tool_name == "log_query":
            result_payload = runtime_result_to_dict(
                query_logs(
                    trace_id=intent_result.entities.get("trace_id"),
                    keyword=query,
                    api_path=intent_result.entities.get("api_path"),
                    limit=5,
                )
            )
            status_value = str(result_payload["status"])
        elif tool_name == "ticket_query":
            result_payload = runtime_result_to_dict(query_tickets(query, limit=3))
            status_value = str(result_payload["status"])
        elif tool_name == "api_doc_search":
            result_payload = runtime_result_to_dict(query_api_reference(query, top_k=3))
            status_value = str(result_payload["status"])
        elif tool_name == "readonly_sql_query":
            status_value = "requires_human_confirm"
            requires_human_confirm = True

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


def _has_mcp_tool_call(state: CodeAgentState, tool_name: str) -> bool:
    return any(item.get("tool_name") == tool_name for item in state.get("mcp_tool_calls", []))


def _latest_mcp_tool_call(state: CodeAgentState, tool_name: str) -> dict[str, object] | None:
    for item in reversed(state.get("mcp_tool_calls", [])):
        if item.get("tool_name") == tool_name:
            return item
    return None


def _intent_entities_from_state(state: CodeAgentState) -> dict[str, str]:
    return classify_codeagent_intent(state["user_query"]).entities


def _mcp_grep_pattern(state: CodeAgentState) -> str | None:
    entities = _intent_entities_from_state(state)
    for key in ("api_path", "table", "status_code"):
        value = entities.get(key)
        if value:
            return value
    normalized_query = str(state.get("normalized_query") or state["user_query"])
    tokens = [token for token in re.split(r"[^A-Za-z0-9_./-]+", normalized_query) if len(token) >= 3]
    stop_words = {"and", "the", "from", "with", "for", "error", "failed", "select", "where"}
    for token in tokens:
        if token.lower() not in stop_words:
            return token
    return None


def _needs_log_mcp_tool(state: CodeAgentState) -> bool:
    query = state["user_query"].casefold()
    if state.get("intent") in {"code_debug", "incident_data_query"}:
        return True
    return any(
        marker in query
        for marker in (
            "error",
            "exception",
            "failed",
            "log",
            "stack",
            "trace",
            "报错",
            "异常",
            "故障",
            "日志",
            "线上",
        )
    )


def _first_grep_match_for_source_view(state: CodeAgentState) -> dict[str, object] | None:
    grep_call = _latest_mcp_tool_call(state, "grep_search_pattern")
    if not grep_call:
        return None
    result = grep_call.get("result", {})
    matches = result.get("matches", []) if isinstance(result, dict) else []
    if not isinstance(matches, list):
        return None
    for match in matches:
        if isinstance(match, dict) and match.get("file_path") and match.get("line_number"):
            return match
    return None


def _next_mcp_tool_call(state: CodeAgentState) -> dict[str, object] | None:
    if int(state.get("mcp_iterations", 0)) >= int(state.get("max_mcp_iterations", 4)):
        return None
    if not _has_mcp_tool_call(state, "search_knowledge_base"):
        return {"name": "search_knowledge_base", "payload": {"query": state["user_query"]}}
    if not _has_mcp_tool_call(state, "grep_search_pattern"):
        pattern = _mcp_grep_pattern(state)
        if pattern:
            return {"name": "grep_search_pattern", "payload": {"pattern": pattern}}
    if _has_mcp_tool_call(state, "grep_search_pattern") and not _has_mcp_tool_call(state, "view_source_code"):
        match = _first_grep_match_for_source_view(state)
        if match:
            line_number = int(match["line_number"])
            return {
                "name": "view_source_code",
                "payload": {
                    "file_path": str(match["file_path"]),
                    "line_start": max(1, line_number - 20),
                    "line_end": line_number + 40,
                },
            }
    if _needs_log_mcp_tool(state) and not _has_mcp_tool_call(state, "fetch_latest_logs"):
        entities = _intent_entities_from_state(state)
        return {
            "name": "fetch_latest_logs",
            "payload": {
                "service_name": "api",
                "lines": 20,
                "filter_keyword": entities.get("api_path") or entities.get("trace_id") or entities.get("status_code"),
            },
        }
    return None


def _run_legacy_agent_chain(state: CodeAgentState) -> CodeAgentState:
    working_state: CodeAgentState = dict(state)
    merged: CodeAgentState = {}

    retrieval_update = context_retrieval_node(working_state)
    working_state.update(retrieval_update)
    merged.update(retrieval_update)
    if not _retrieval_quality_is_sufficient(working_state):
        merged.update({"next_mcp_tool": None, "agent_core_status": "retrieval_blocked"})
        return merged

    for node in (code_analyst_node, tool_executor_node, reviewer_node, writer_node):
        update = node(working_state)
        working_state.update(update)
        merged.update(update)

    merged.update({"next_mcp_tool": None, "agent_core_status": "answer_ready"})
    return merged


def agent_core_node(state: CodeAgentState) -> CodeAgentState:
    if state.get("workflow_status") in {"answer_generated", "retrieval_blocked"}:
        return {"next_mcp_tool": None}
    next_tool = _next_mcp_tool_call(state)
    if next_tool:
        return {
            "next_mcp_tool": next_tool,
            "agent_core_status": "tool_requested",
            "workflow_status": "mcp_tool_requested",
        }
    return _run_legacy_agent_chain(state)


def execute_mcp_tool_node(state: CodeAgentState) -> CodeAgentState:
    tool_call = state.get("next_mcp_tool") or {}
    tool_name = str(tool_call.get("name") or "")
    payload = dict(tool_call.get("payload") or {})
    if not tool_name:
        return {"next_mcp_tool": None, "workflow_status": "mcp_tool_skipped"}

    started_at = time.perf_counter()
    result = execute_mcp_tool(tool_name, payload)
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


def _route_after_intent_router(state: CodeAgentState) -> str:
    return state.get("route_type") or "agent_workloop"


def _route_after_agent_core(state: CodeAgentState) -> str:
    if state.get("next_mcp_tool"):
        return "execute_mcp_tool"
    if state.get("workflow_status") == "retrieval_blocked":
        return "blocked"
    return "complete"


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
        return ["intent_router", "direct_llm"]
    return [
        "intent_router",
        "agent_core",
        "execute_mcp_tool",
        "retrieval",
        "code_analyst",
        "tool_executor",
        "reviewer",
        "writer",
    ]


def _completed_result_payload(
    *,
    topic: str,
    requested_by: str,
    state: CodeAgentState,
    active_agent_payload: dict[str, object],
) -> dict[str, object]:
    review_result = state.get("review_result", {})
    route_type = str(state.get("route_type") or "agent_workloop")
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
        "plan": state.get("task_plan", []),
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
    try:
        yield emit(
            "workflow_started",
            "workflow",
            "CodeAgent workflow started.",
            query=topic,
            agent=active_agent_payload,
        )

        state.update(intent_router_node(state))
        route_type = str(state.get("route_type") or "agent_workloop")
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
            "plan": state.get("task_plan", []),
        }
        yield emit(
            "intent_routed",
            "intent_router",
            "Intent routed to Direct LLM or Agent Workloop.",
            **intent_payload,
        )
        yield emit(
            "intent_recognized",
            "intent",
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

        while True:
            state.update(agent_core_node(state))
            tool_call = state.get("next_mcp_tool")
            if not tool_call:
                break
            yield emit(
                "mcp_tool_call_started",
                "mcp_tool_calling",
                f"MCP tool planned or started: {tool_call.get('name')}.",
                tool=tool_call.get("name"),
                payload=tool_call.get("payload", {}),
            )
            state.update(execute_mcp_tool_node(state))
            trace = (state.get("mcp_tool_calls") or [{}])[-1]
            yield emit(
                "mcp_tool_call_completed",
                "mcp_tool_calling",
                f"MCP tool finished: {trace.get('tool_name')}.",
                tool=trace.get("tool_name"),
                status=trace.get("status"),
                payload=trace.get("payload", {}),
                result=trace.get("result", {}),
                trace=trace,
            )

        retrieved_context = state.get("retrieved_context", [])
        if state.get("retrieval_quality"):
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


@lru_cache(maxsize=1)#表示graph只构建一次，后面复用缓存
def _legacy_build_codeagent_graph_unused():
    graph_builder = StateGraph(CodeAgentState)#创建一个LangGraph状态机
    graph_builder.add_node("planner", _instrumented_node("planner", planner_node))
    graph_builder.add_node("retrieval", _instrumented_node("retrieval", context_retrieval_node))
    graph_builder.add_node("code_analyst", _instrumented_node("code_analyst", code_analyst_node))
    graph_builder.add_node("tool_executor", _instrumented_node("tool_executor", tool_executor_node))
    graph_builder.add_node("reviewer", _instrumented_node("reviewer", reviewer_node))
    graph_builder.add_node("writer", _instrumented_node("writer", writer_node))
    graph_builder.add_edge(START, "planner")
    graph_builder.add_edge("planner", "retrieval")
    graph_builder.add_conditional_edges(
        "retrieval",
        _route_after_retrieval,
        {
            "continue": "code_analyst",
            "direct_answer": "writer",
            "blocked": END,
        },
    )
    graph_builder.add_edge("code_analyst", "tool_executor")
    graph_builder.add_edge("tool_executor", "reviewer")
    graph_builder.add_edge("reviewer", "writer")
    graph_builder.add_edge("writer", END)
    return graph_builder.compile()


@lru_cache(maxsize=1)
def build_codeagent_graph():
    graph_builder = StateGraph(CodeAgentState)
    graph_builder.add_node("intent_router", _instrumented_node("intent_router", intent_router_node))
    graph_builder.add_node("direct_llm", _instrumented_node("direct_llm", direct_llm_node))
    graph_builder.add_node("agent_core", _instrumented_node("agent_core", agent_core_node))
    graph_builder.add_node("execute_mcp_tool", _instrumented_node("execute_mcp_tool", execute_mcp_tool_node))
    graph_builder.add_edge(START, "intent_router")
    graph_builder.add_conditional_edges(
        "intent_router",
        _route_after_intent_router,
        {
            "direct_llm": "direct_llm",
            "agent_workloop": "agent_core",
        },
    )
    graph_builder.add_edge("direct_llm", END)
    graph_builder.add_conditional_edges(
        "agent_core",
        _route_after_agent_core,
        {
            "execute_mcp_tool": "execute_mcp_tool",
            "complete": END,
            "blocked": END,
        },
    )
    graph_builder.add_edge("execute_mcp_tool", "agent_core")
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
    route_type = str(final_state.get("route_type") or "agent_workloop")
    agents = ["intent_router", "direct_llm"] if route_type == "direct_llm" else [
        "intent_router",
        "agent_core",
        "execute_mcp_tool",
        "retrieval",
        "code_analyst",
        "tool_executor",
        "reviewer",
        "writer",
    ]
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
        "plan": final_state.get("task_plan", []),
        "findings": review_result.get("findings", []),
        "tool_results": final_state.get("tool_results", []),
        "mcp_tool_calls": final_state.get("mcp_tool_calls", []),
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
