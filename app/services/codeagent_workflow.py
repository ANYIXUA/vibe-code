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
    review_result: dict[str, object]
    final_answer: str
    workflow_status: str


def planner_node(state: CodeAgentState) -> CodeAgentState:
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


def context_retrieval_node(state: CodeAgentState) -> CodeAgentState:
    query = state["user_query"]
    scopes = state.get("retrieval_scopes") or classify_codeagent_intent(query).retrieval_scopes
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


def _route_after_retrieval(state: CodeAgentState) -> str:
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


def stream_codeagent_workflow_events(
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


@lru_cache(maxsize=1)#表示graph只构建一次，后面复用缓存
def build_codeagent_graph():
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
            "blocked": END,
        },
    )
    graph_builder.add_edge("code_analyst", "tool_executor")
    graph_builder.add_edge("tool_executor", "reviewer")
    graph_builder.add_edge("reviewer", "writer")
    graph_builder.add_edge("writer", END)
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
    return {
        "topic": topic,
        "requested_by": requested_by,
        "agent": final_state.get("agent", serialize_agent_profile(active_agent)),
        "status": final_state.get("workflow_status", "answer_generated"),
        "risk_level": final_state.get("risk_level", "low"),
        "confidence": final_state.get("confidence", 0.0),
        "intent": final_state.get("intent"),
        "retrieval_scopes": final_state.get("retrieval_scopes", []),
        "executable_tools": final_state.get("executable_tools", []),
        "human_review_required": final_state.get("human_review_required", False),
        "plan": final_state.get("task_plan", []),
        "findings": review_result.get("findings", []),
        "tool_results": final_state.get("tool_results", []),
        "review": review_result,
        "final_report": final_state.get("final_answer", ""),
        "research_evidence": final_state.get("research_evidence", []),
        "research_rounds": final_state.get("research_rounds", 1),
        "evidence_score": final_state.get("evidence_score", 0.0),
        "gaps": final_state.get("gaps", []),
        "conflicts": final_state.get("conflicts", []),
        "retrieval_quality": final_state.get("retrieval_quality", {}),
        "agents": ["planner", "retrieval", "code_analyst", "tool_executor", "reviewer", "writer"],
    }
