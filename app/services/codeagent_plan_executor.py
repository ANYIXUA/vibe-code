from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Literal, Mapping, Protocol, TypedDict

from app.services.codeagent_intent import IntentResult
from app.services.codeagent_intent import classify_codeagent_intent
from app.services.codeagent_tool_gateway import (
    ToolCallContext,
    ToolCallRequest,
    ToolObservation,
)


PlanStepStatus = Literal["pending", "running", "completed", "blocked", "human_confirm_required"]
ExecutorStatus = Literal[
    "success",
    "blocked",
    "failed",
    "max_iterations_reached",
    "permission_denied",
    "human_confirm_required",
    "human_rejected",
]
PlannerAction = Literal[
    "continue_next_step",
    "revise_plan",
    "finish_with_answer",
    "block_due_to_missing_evidence",
    "human_confirm_required",
]


class PlanStep(TypedDict):
    id: str
    title: str
    objective: str
    allowed_tools: list[str]
    success_criteria: list[str]
    expected_observations: list[str]
    risk_level: str
    max_iterations: int
    status: PlanStepStatus


class ReActTraceItem(TypedDict):
    iteration: int
    thought_summary: str
    action: dict[str, object]
    observation: dict[str, object]
    timestamp: str
    duration_ms: int


class ExecutorReport(TypedDict):
    step_id: str
    status: ExecutorStatus
    summary: str
    observations: list[dict[str, object]]
    evidence: list[dict[str, object]]
    gaps: list[str]
    conflicts: list[dict[str, object]]
    retrieval_quality: dict[str, object] | None
    tool_results: list[dict[str, object]]
    confidence: float
    react_trace: list[ReActTraceItem]


class PlannerDecision(TypedDict):
    action: PlannerAction
    reason: str
    next_step_id: str | None
    revised_plan: list[PlanStep] | None


HUMAN_CONFIRM_STATUSES = {"human_confirm_required", "requires_human_confirm"}
BLOCKING_STATUSES = {"blocked", "failed", "max_iterations_reached", "permission_denied"}


class ToolGateway(Protocol):
    def execute(self, request: ToolCallRequest) -> ToolObservation: ...


def create_initial_plan(intent_result: IntentResult, agent_name: str) -> list[PlanStep]:
    if intent_result.intent == "general_knowledge":
        return []

    steps: list[PlanStep] = [
        {
            "id": "step-1",
            "title": "Collect evidence",
            "objective": "Retrieve project and documentation evidence relevant to the user goal.",
            "allowed_tools": ["deepresearch_retrieval", "search_knowledge_base", "knowledge_search", "api_doc_search"],
            "success_criteria": ["retrieval_quality.status is sufficient"],
            "expected_observations": ["retrieved_context", "research_evidence", "retrieval_quality"],
            "risk_level": "low",
            "max_iterations": 3,
            "status": "pending",
        },
    ]
    needs_code_step = bool({"code", "code_symbols", "call_graph", "api_docs"} & set(intent_result.retrieval_scopes))
    if needs_code_step:
        steps.append(
            {
                "id": "step-2",
                "title": "Inspect code path",
                "objective": "Find concrete routes, symbols, snippets, and call graph evidence.",
                "allowed_tools": ["code_symbol_search", "call_graph_query", "grep_search_pattern", "view_source_code"],
                "success_criteria": ["at least one cited code reference is found"],
                "expected_observations": ["code_refs", "source_snippets", "call_graph"],
                "risk_level": "low",
                "max_iterations": 4,
                "status": "pending",
            }
        )
    runtime_tools = [
        tool
        for tool in intent_result.executable_tools
        if tool in {"log_query", "error_code_query", "readonly_sql_query", "ticket_query"}
    ]
    if runtime_tools:
        steps.append(
            {
                "id": "step-3",
                "title": "Check runtime symptoms",
                "objective": "Inspect governed runtime, error, ticket, or SQL observations required by the intent.",
                "allowed_tools": runtime_tools,
                "success_criteria": ["runtime observation supports, blocks, or rules out the suspected symptom"],
                "expected_observations": ["tool_results"],
                "risk_level": intent_result.risk_level,
                "max_iterations": 2,
                "status": "pending",
            }
        )
    return steps


def current_plan_step(state: Mapping[str, object]) -> PlanStep | None:
    plan = list(state.get("plan") or [])
    cursor = int(state.get("current_step_index") or 0)
    for raw_step in plan[cursor:]:
        step = dict(raw_step)
        if step.get("status") in {"pending", "running"}:
            return step  # type: ignore[return-value]
    return None


def append_executor_report(state: Mapping[str, object], report: ExecutorReport) -> dict[str, object]:
    plan: list[PlanStep] = [dict(step) for step in list(state.get("plan") or [])]  # type: ignore[list-item]
    next_status: PlanStepStatus = "completed" if report["status"] == "success" else "blocked"
    if report["status"] in HUMAN_CONFIRM_STATUSES:
        next_status = "human_confirm_required"
    for index, step in enumerate(plan):
        if step["id"] == report["step_id"]:
            plan[index] = {**step, "status": next_status}
            break
    return {
        "plan": plan,
        "executor_reports": list(state.get("executor_reports") or []) + [report],
    }


def evaluate_planner_decision(state: Mapping[str, object]) -> PlannerDecision:
    reports = list(state.get("executor_reports") or [])
    latest = dict(reports[-1]) if reports else {}
    latest_status = latest.get("status")
    if latest_status in HUMAN_CONFIRM_STATUSES:
        return {
            "action": "human_confirm_required",
            "reason": "Executor stopped for human confirmation.",
            "next_step_id": None,
            "revised_plan": None,
        }
    if latest_status == "human_rejected":
        return {
            "action": "finish_with_answer",
            "reason": "The user rejected the pending tool call; finish without requesting it again.",
            "next_step_id": None,
            "revised_plan": None,
        }
    if latest_status in BLOCKING_STATUSES:
        quality = latest.get("retrieval_quality") if isinstance(latest.get("retrieval_quality"), dict) else {}
        if quality.get("status") == "insufficient":
            return {
                "action": "finish_with_answer",
                "reason": "DeepResearch evidence quality is insufficient; finish with a low-confidence disclosure.",
                "next_step_id": None,
                "revised_plan": None,
            }
        reason = "Execution failed or was blocked before a safe answer could be produced."
        return {
            "action": "block_due_to_missing_evidence",
            "reason": reason,
            "next_step_id": None,
            "revised_plan": None,
        }
    next_step = current_plan_step(state)
    if next_step:
        return {
            "action": "continue_next_step",
            "reason": f"Continue with {next_step['id']}.",
            "next_step_id": next_step["id"],
            "revised_plan": None,
        }
    return {
        "action": "finish_with_answer",
        "reason": "All plan steps are complete.",
        "next_step_id": None,
        "revised_plan": None,
    }


def execute_react_action(
    state: Mapping[str, object],
    action: Mapping[str, object],
    tool_gateway: ToolGateway,
    *,
    step_id: str | None = None,
    iteration: int = 1,
) -> dict[str, object]:
    tool_name = str(action.get("tool") or action.get("name") or "")
    payload = dict(action.get("args") or action.get("payload") or {})
    started_at = time.perf_counter()

    if not tool_name:
        return _blocked_observation(
            tool_name,
            payload,
            None,
            started_at,
            "failed",
            "No ReAct tool was selected.",
        )

    task_id = str(state.get("task_id") or "")
    request = ToolCallRequest(
        tool_call_id=str(action.get("tool_call_id") or _tool_call_id(task_id, step_id, iteration, tool_name, payload)),
        context=ToolCallContext(
            task_id=task_id,
            session_id=str(state.get("session_id") or ""),
            tenant_id=str(state.get("tenant_id") or ""),
            permission_tags=tuple(str(tag) for tag in list(state.get("permission_tags") or [])),
            requested_by=str(state.get("requested_by") or ""),
            user_role=str(state.get("user_role") or "user"),
            agent_name=str(state.get("agent_name") or "general"),
        ),
        tool_name=tool_name,
        arguments=payload,
        confirmation_token=(
            str(action.get("confirmation_token")) if action.get("confirmation_token") else None
        ),
    )
    gateway_observation = tool_gateway.execute(request)
    duration_ms = int((time.perf_counter() - started_at) * 1000)
    status = {
        "succeeded": "success",
        "waiting_confirmation": "requires_human_confirm",
        "invalid_confirmation": "requires_human_confirm",
        "invalid_arguments": "failed",
        "invalid_request": "failed",
        "conflict": "failed",
        "in_progress": "blocked",
    }.get(gateway_observation.status, gateway_observation.status)
    if gateway_observation.error_code == "HUMAN_REJECTED_TOOL_CALL":
        status = "human_rejected"
    return {
        "tool_call_id": gateway_observation.tool_call_id,
        "tool_name": gateway_observation.tool_name,
        "payload": payload,
        "status": status,
        "result": gateway_observation.result,
        "error_code": gateway_observation.error_code,
        "permission_action": gateway_observation.permission_action,
        "permission_reason": gateway_observation.reason or gateway_observation.error_code or "ToolPolicyGateway decision.",
        "requires_human_confirm": gateway_observation.requires_human_confirm,
        "risk_level": _risk_level_for_tool(gateway_observation.tool_name),
        "duration_ms": duration_ms,
        "timestamp": _utc_timestamp(),
    }


def executor_react_step(
    state: Mapping[str, object],
    tool_gateway: ToolGateway,
) -> dict[str, object]:
    step = current_plan_step(state)
    if step is None:
        return {"workflow_status": "no_plan_step"}

    observations: list[dict[str, object]] = []
    trace: list[ReActTraceItem] = []
    for iteration, action in enumerate(_actions_for_step(step, state), start=1):
        if iteration > int(step.get("max_iterations") or 1):
            break
        thought = _thought_for_action(step, action, observations)
        observation = execute_react_action(
            state,
            action,
            tool_gateway,
            step_id=str(step.get("id") or "step"),
            iteration=iteration,
        )
        observations.append(observation)
        trace.append(
            {
                "iteration": iteration,
                "thought_summary": thought,
                "action": dict(action),
                "observation": observation,
                "timestamp": str(observation.get("timestamp") or _utc_timestamp()),
                "duration_ms": int(observation.get("duration_ms") or 0),
            }
        )
        if _observation_should_stop(observation):
            break

    report = _build_executor_report(step, observations, trace)
    return _executor_update(state, report)


def _tool_call_id(
    task_id: str,
    step_id: str | None,
    iteration: int,
    tool_name: str,
    payload: dict[str, object],
) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{tool_name}:{encoded}".encode("utf-8")).hexdigest()[:16]
    return f"{task_id}:{step_id or 'step'}:{iteration}:{digest}"[:120]


def _actions_for_step(step: Mapping[str, object], state: Mapping[str, object]) -> list[dict[str, object]]:
    allowed_tools = [str(tool) for tool in step.get("allowed_tools", [])]
    query = str(state.get("user_query") or "")
    if "deepresearch_retrieval" in allowed_tools:
        actions: list[dict[str, object]] = []
        if "search_knowledge_base" in allowed_tools:
            actions.append({"tool": "search_knowledge_base", "args": {"query": query}})
        actions.append(
            {
                "tool": "deepresearch_retrieval",
                "args": {
                    "user_query": query,
                    "intent": state.get("intent"),
                    "normalized_query": state.get("normalized_query"),
                    "retrieval_scopes": list(state.get("retrieval_scopes") or []),
                    "task_plan": list(state.get("task_plan") or []),
                },
            }
        )
        return actions
    if "grep_search_pattern" in allowed_tools:
        actions = [{"tool": "grep_search_pattern", "args": {"pattern": _grep_pattern_for_query(query)}}]
        if "code_symbol_search" in allowed_tools:
            actions.append({"tool": "code_symbol_search", "args": {"query": query, "top_k": 6}})
        if "fetch_latest_logs" in allowed_tools:
            actions.append(
                {
                    "tool": "fetch_latest_logs",
                    "args": {"service_name": "api", "lines": 80, "filter_keyword": query},
                }
            )
        if "log_query" in allowed_tools:
            actions.append({"tool": "log_query", "args": _runtime_payload("log_query", state)})
        return actions
    if "code_symbol_search" in allowed_tools:
        actions = [{"tool": "code_symbol_search", "args": {"query": query, "top_k": 6}}]
        if "call_graph_query" in allowed_tools:
            actions.append({"tool": "call_graph_query", "args": {"query": query, "top_k": 2, "max_related": 8}})
        return actions

    ordered_runtime_tools = [
        tool
        for tool in ("error_code_query", "ticket_query", "log_query", "readonly_sql_query")
        if tool in allowed_tools
    ]
    return [{"tool": tool, "args": _runtime_payload(tool, state)} for tool in ordered_runtime_tools]


def _grep_pattern_for_query(query: str) -> str:
    pattern = " ".join(query.split())
    return pattern[:160] if pattern else "CodeAgent"


def _runtime_payload(tool_name: str, state: Mapping[str, object]) -> dict[str, object]:
    query = str(state.get("user_query") or "")
    intent_result = classify_codeagent_intent(query)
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
    if tool_name == "readonly_sql_query":
        return {"sql": entities.get("sql") or query, "max_rows": 10, "human_confirmed": False}
    return {"query": query}


def _thought_for_action(
    step: Mapping[str, object],
    action: Mapping[str, object],
    observations: list[dict[str, object]],
) -> str:
    tool_name = str(action.get("tool") or action.get("name") or "")
    return (
        f"Working on {step.get('id')}: {step.get('objective')} "
        f"Need observation {len(observations) + 1}; next action is {tool_name}."
    )


def _observation_should_stop(observation: Mapping[str, object]) -> bool:
    status = str(observation.get("status") or "")
    if status in {
        "permission_denied",
        "requires_human_confirm",
        "human_rejected",
        "failed",
        "blocked",
    }:
        return True
    return False


def _build_executor_report(
    step: PlanStep,
    observations: list[dict[str, object]],
    trace: list[ReActTraceItem],
) -> ExecutorReport:
    status: ExecutorStatus = "success"
    if not observations:
        status = "max_iterations_reached"
    elif any(item.get("status") == "requires_human_confirm" for item in observations):
        status = "human_confirm_required"
    elif any(item.get("status") == "permission_denied" for item in observations):
        status = "permission_denied"
    elif any(item.get("status") == "human_rejected" for item in observations):
        status = "human_rejected"
    elif any(item.get("status") in {"failed", "blocked"} for item in observations):
        status = "failed"

    retrieval_quality = _latest_retrieval_quality(observations)

    return {
        "step_id": step["id"],
        "status": status,
        "summary": _executor_summary(step, status, observations),
        "observations": observations,
        "evidence": _evidence_from_observations(observations),
        "gaps": _gaps_from_observations(observations),
        "conflicts": _conflicts_from_observations(observations),
        "retrieval_quality": retrieval_quality,
        "tool_results": [_tool_result_from_observation(item) for item in observations if _is_runtime_tool(item)],
        "confidence": 0.8 if status == "success" else 0.3,
        "react_trace": trace,
    }


def _executor_update(state: Mapping[str, object], report: ExecutorReport) -> dict[str, object]:
    update = append_executor_report(state, report)
    for observation in report["observations"]:
        _merge_observation_fields(update, state, observation)
    update["react_trace"] = list(state.get("react_trace") or []) + report["react_trace"]
    update["tool_results"] = list(state.get("tool_results") or []) + report["tool_results"]
    update["mcp_tool_calls"] = list(state.get("mcp_tool_calls") or []) + [
        _mcp_trace_from_observation(item) for item in report["observations"]
    ]
    update["workflow_status"] = "executor_reported"
    return update


def _merge_observation_fields(
    update: dict[str, object],
    state: Mapping[str, object],
    observation: Mapping[str, object],
) -> None:
    result = observation.get("result") if isinstance(observation.get("result"), dict) else {}
    if "retrieved_context" in result:
        update["retrieved_context"] = list(result.get("retrieved_context") or [])
        update["research_evidence"] = list(result.get("research_evidence") or [])
        update["research_rounds"] = int(result.get("research_rounds") or 1)
        update["evidence_score"] = float(result.get("evidence_score") or 0.0)
        update["gaps"] = list(result.get("gaps") or [])
        update["conflicts"] = list(result.get("conflicts") or [])
        update["retrieval_quality"] = dict(result.get("retrieval_quality") or {})
    if observation.get("tool_name") == "code_symbol_search":
        code_refs = list(state.get("code_refs") or [])
        for symbol in list(result.get("symbols") or []):
            if isinstance(symbol, dict):
                code_refs.append(
                    {
                        "path": symbol.get("path"),
                        "symbol": symbol.get("qualified_name"),
                        "citation": symbol.get("citation"),
                        "reason": symbol.get("match_reason"),
                    }
                )
        update["code_refs"] = code_refs
    if observation.get("tool_name") == "grep_search_pattern":
        code_refs = list(update.get("code_refs") or state.get("code_refs") or [])
        for match in list(result.get("matches") or []):
            if isinstance(match, dict):
                file_path = str(match.get("file_path") or "")
                line_number = int(match.get("line_number") or 0)
                citation = f"{file_path}:{line_number}" if file_path and line_number else file_path
                code_refs.append(
                    {
                        "path": file_path,
                        "symbol": "grep_search_pattern",
                        "citation": citation,
                        "reason": str(match.get("text") or "")[:300],
                    }
                )
        update["code_refs"] = code_refs
    if observation.get("tool_name") == "call_graph_query":
        graph = result.get("graph") if isinstance(result.get("graph"), dict) else {}
        update["review_result"] = {
            "findings": [
                f"Call graph contains {len(graph.get('nodes', []))} nodes and {len(graph.get('edges', []))} edges."
            ]
        }


def _latest_retrieval_quality(observations: list[dict[str, object]]) -> dict[str, object] | None:
    for observation in reversed(observations):
        result = observation.get("result") if isinstance(observation.get("result"), dict) else {}
        quality = result.get("retrieval_quality") if isinstance(result, dict) else None
        if isinstance(quality, dict):
            return dict(quality)
    return None


def _evidence_from_observations(observations: list[dict[str, object]]) -> list[dict[str, object]]:
    for observation in reversed(observations):
        result = observation.get("result") if isinstance(observation.get("result"), dict) else {}
        evidence = result.get("research_evidence") if isinstance(result, dict) else None
        if isinstance(evidence, list):
            return [dict(item) for item in evidence if isinstance(item, dict)]
    return []


def _gaps_from_observations(observations: list[dict[str, object]]) -> list[str]:
    for observation in reversed(observations):
        result = observation.get("result") if isinstance(observation.get("result"), dict) else {}
        gaps = result.get("gaps") if isinstance(result, dict) else None
        if isinstance(gaps, list):
            return [str(item) for item in gaps]
    return []


def _conflicts_from_observations(observations: list[dict[str, object]]) -> list[dict[str, object]]:
    for observation in reversed(observations):
        result = observation.get("result") if isinstance(observation.get("result"), dict) else {}
        conflicts = result.get("conflicts") if isinstance(result, dict) else None
        if isinstance(conflicts, list):
            return [dict(item) for item in conflicts if isinstance(item, dict)]
    return []


def _tool_result_from_observation(observation: Mapping[str, object]) -> dict[str, object]:
    return {
        "tool": observation.get("tool_name"),
        "status": observation.get("status"),
        "risk_level": observation.get("risk_level"),
        "permission_action": observation.get("permission_action"),
        "permission_reason": observation.get("permission_reason"),
        "requires_human_confirm": observation.get("requires_human_confirm"),
        "payload": observation.get("payload", {}),
        "duration_ms": observation.get("duration_ms", 0),
        "result": observation.get("result"),
    }


def _mcp_trace_from_observation(observation: Mapping[str, object]) -> dict[str, object]:
    return {
        "tool_name": observation.get("tool_name"),
        "payload": observation.get("payload", {}),
        "status": observation.get("status"),
        "result": observation.get("result", {}),
        "duration_ms": observation.get("duration_ms", 0),
        "timestamp": observation.get("timestamp"),
    }


def _blocked_observation(
    tool_name: str,
    payload: dict[str, object],
    permission: object,
    started_at: float,
    status: str,
    summary: str,
) -> dict[str, object]:
    duration_ms = int((time.perf_counter() - started_at) * 1000)
    return {
        "tool_name": tool_name,
        "payload": payload,
        "status": status,
        "result": {"status": status, "summary": summary},
        "permission_action": getattr(permission, "action", "deny"),
        "permission_reason": getattr(permission, "reason", summary),
        "requires_human_confirm": status == "requires_human_confirm",
        "risk_level": _risk_level_for_tool(tool_name),
        "duration_ms": duration_ms,
        "timestamp": _utc_timestamp(),
    }


def _executor_summary(step: Mapping[str, object], status: str, observations: list[dict[str, object]]) -> str:
    return f"{step.get('id')} finished with {status} after {len(observations)} ReAct observation(s)."


def _risk_level_for_tool(tool_name: str) -> str:
    if tool_name in {"log_query", "readonly_sql_query", "ticket_query", "fetch_latest_logs"}:
        return "medium"
    return "low"


def _is_runtime_tool(observation: Mapping[str, object]) -> bool:
    return observation.get("tool_name") in {
        "grep_search_pattern",
        "fetch_latest_logs",
        "log_query",
        "error_code_query",
        "readonly_sql_query",
        "ticket_query",
    }


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()
