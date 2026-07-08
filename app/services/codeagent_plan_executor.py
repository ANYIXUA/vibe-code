from __future__ import annotations

from typing import Literal, Mapping, TypedDict

from app.services.codeagent_intent import IntentResult


PlanStepStatus = Literal["pending", "running", "completed", "blocked", "human_confirm_required"]
ExecutorStatus = Literal[
    "success",
    "blocked",
    "failed",
    "max_iterations_reached",
    "permission_denied",
    "human_confirm_required",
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
        },
    ]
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
    if latest_status in BLOCKING_STATUSES:
        quality = latest.get("retrieval_quality") if isinstance(latest.get("retrieval_quality"), dict) else {}
        reason = "Execution failed or was blocked before a safe answer could be produced."
        if quality.get("status") == "insufficient":
            reason = "DeepResearch evidence quality is insufficient."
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
