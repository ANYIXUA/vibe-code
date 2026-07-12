from app.services.codeagent_intent import classify_codeagent_intent
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_plan_executor import (
    append_executor_report,
    create_initial_plan,
    current_plan_step,
    execute_react_action,
    executor_react_step,
    evaluate_planner_decision,
)
from app.services.codeagent_tool_gateway import ToolObservation


class FakeToolGateway:
    def __init__(self, caller=None) -> None:
        self.requests = []
        self.caller = caller

    def execute(self, request):
        self.requests.append(request)
        if self.caller is not None:
            result = self.caller(request.tool_name, request.arguments)
            return ToolObservation(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                status="succeeded" if result.status == "success" else "failed",
                permission_action="allow",
                requires_human_confirm=False,
                result=result.result,
                error_code=None,
            )
        return ToolObservation(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            status="succeeded",
            permission_action="allow",
            requires_human_confirm=False,
            result={"status": "success", "summary": "gateway evidence"},
            error_code=None,
        )


def test_create_initial_plan_for_debug_query_has_evidence_code_and_runtime_steps() -> None:
    intent = classify_codeagent_intent("接口 /api/v1/code-agent/tasks 报错 422，帮我排查")

    plan = create_initial_plan(intent, "general")

    assert [step["id"] for step in plan] == ["step-1", "step-2", "step-3"]
    assert plan[0]["title"] == "Collect evidence"
    assert "deepresearch_retrieval" in plan[0]["allowed_tools"]
    assert "code_symbol_search" in plan[1]["allowed_tools"]
    assert "error_code_query" in plan[2]["allowed_tools"]
    assert all(step["status"] == "pending" for step in plan)


def test_create_initial_plan_for_general_knowledge_returns_no_steps() -> None:
    intent = classify_codeagent_intent("HTTP 是什么意思")

    plan = create_initial_plan(intent, "general")

    assert intent.intent == "general_knowledge"
    assert plan == []


def test_current_plan_step_returns_first_pending_step() -> None:
    intent = classify_codeagent_intent("解释 CodeAgentState 怎么工作")
    plan = create_initial_plan(intent, "general")
    state = {"plan": [{**plan[0], "status": "completed"}, *plan[1:]], "current_step_index": 0}

    step = current_plan_step(state)

    assert step is not None
    assert step["id"] == "step-2"


def test_append_executor_report_marks_step_completed() -> None:
    intent = classify_codeagent_intent("解释 CodeAgentState 怎么工作")
    plan = create_initial_plan(intent, "general")

    update = append_executor_report(
        {"plan": plan, "executor_reports": []},
        {
            "step_id": "step-1",
            "status": "success",
            "summary": "ok",
            "observations": [],
            "evidence": [],
            "gaps": [],
            "conflicts": [],
            "retrieval_quality": None,
            "tool_results": [],
            "confidence": 0.8,
            "react_trace": [],
        },
    )

    assert update["plan"][0]["status"] == "completed"
    assert update["executor_reports"][0]["step_id"] == "step-1"


def test_append_executor_report_marks_ask_gated_step_for_human_confirmation() -> None:
    intent = classify_codeagent_intent("接口 /api/v1/code-agent/tasks 报错 422，帮我排查")
    plan = create_initial_plan(intent, "general")

    update = append_executor_report(
        {"plan": plan, "executor_reports": []},
        {
            "step_id": "step-3",
            "status": "requires_human_confirm",
            "summary": "ask-gated tool needs confirmation",
            "observations": [],
            "evidence": [],
            "gaps": [],
            "conflicts": [],
            "retrieval_quality": None,
            "tool_results": [],
            "confidence": 0.1,
            "react_trace": [],
        },
    )

    assert update["plan"][2]["status"] == "human_confirm_required"


def test_planner_decision_finishes_with_disclosure_on_insufficient_retrieval() -> None:
    decision = evaluate_planner_decision(
        {
            "plan": [{"id": "step-1", "status": "blocked"}],
            "executor_reports": [
                {
                    "step_id": "step-1",
                    "status": "blocked",
                    "summary": "retrieval blocked",
                    "retrieval_quality": {"status": "insufficient"},
                    "gaps": ["no citations"],
                    "observations": [],
                    "evidence": [],
                    "conflicts": [],
                    "tool_results": [],
                    "confidence": 0.0,
                    "react_trace": [],
                }
            ],
        }
    )

    assert decision["action"] == "finish_with_answer"
    assert "insufficient" in decision["reason"]


def test_planner_decision_handles_raw_ask_gated_status() -> None:
    decision = evaluate_planner_decision(
        {
            "plan": [{"id": "step-1", "status": "blocked"}],
            "executor_reports": [
                {
                    "step_id": "step-1",
                    "status": "requires_human_confirm",
                    "summary": "tool requires confirmation",
                    "retrieval_quality": None,
                    "gaps": [],
                    "observations": [],
                    "evidence": [],
                    "conflicts": [],
                    "tool_results": [],
                    "confidence": 0.0,
                    "react_trace": [],
                }
            ],
        }
    )

    assert decision["action"] == "human_confirm_required"


def test_planner_finishes_after_human_rejects_tool_call() -> None:
    decision = evaluate_planner_decision(
        {
            "plan": [{"id": "step-1", "status": "blocked"}],
            "executor_reports": [
                {
                    "step_id": "step-1",
                    "status": "human_rejected",
                    "summary": "user rejected tool",
                    "retrieval_quality": None,
                    "observations": [],
                    "evidence": [],
                    "gaps": [],
                    "conflicts": [],
                    "tool_results": [],
                    "confidence": 0.0,
                    "react_trace": [],
                }
            ],
        }
    )

    assert decision["action"] == "finish_with_answer"
    assert "rejected" in decision["reason"]


def test_planner_decision_does_not_finish_after_failed_executor_outcome() -> None:
    for status in ["failed", "max_iterations_reached", "permission_denied", "blocked"]:
        decision = evaluate_planner_decision(
            {
                "plan": [{"id": "step-1", "status": "blocked"}],
                "executor_reports": [
                    {
                        "step_id": "step-1",
                        "status": status,
                        "summary": f"{status} outcome",
                        "retrieval_quality": None,
                        "gaps": [],
                        "observations": [],
                        "evidence": [],
                        "conflicts": [],
                        "tool_results": [],
                        "confidence": 0.0,
                        "react_trace": [],
                    }
                ],
            }
        )

        assert decision["action"] != "finish_with_answer"


def test_execute_react_action_calls_mcp_client_and_normalizes_observation() -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_tool_caller(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        calls.append((tool_name, payload))
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={"status": "success", "summary": "evidence found", "data": {"value": 1}},
        )

    observation = execute_react_action(
        {"agent_name": "general", "user_role": "admin"},
        {"tool": "search_knowledge_base", "args": {"query": "422"}},
        FakeToolGateway(fake_tool_caller),
    )

    assert calls == [("search_knowledge_base", {"query": "422"})]
    assert observation["tool_name"] == "search_knowledge_base"
    assert observation["status"] == "success"
    assert observation["permission_action"] == "allow"
    assert observation["requires_human_confirm"] is False


def test_executor_routes_tool_calls_through_gateway_with_persisted_context() -> None:
    gateway = FakeToolGateway()
    intent = classify_codeagent_intent("SSE progress events executor evidence")
    plan = create_initial_plan(intent, "general")

    update = executor_react_step(
        {
            "task_id": "task-1",
            "session_id": "session-1",
            "tenant_id": "tenant-a",
            "permission_tags": ["public"],
            "requested_by": "alice",
            "user_query": "SSE progress events executor evidence",
            "agent_name": "general",
            "user_role": "developer",
            "intent": intent.intent,
            "normalized_query": intent.normalized_query,
            "retrieval_scopes": intent.retrieval_scopes,
            "task_plan": [step["objective"] for step in plan],
            "plan": plan,
            "executor_reports": [],
            "mcp_tool_calls": [],
            "react_trace": [],
        },
        gateway,
    )

    assert len(gateway.requests) == 2
    first = gateway.requests[0]
    assert first.context.task_id == "task-1"
    assert first.context.tenant_id == "tenant-a"
    assert first.context.permission_tags == ("public",)
    assert first.tool_call_id.startswith("task-1:step-1:1:")
    assert update["executor_reports"][0]["status"] == "success"


def test_execute_react_action_stops_for_human_confirmation() -> None:
    class AskGateway:
        def execute(self, request):
            return ToolObservation(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                status="waiting_confirmation",
                permission_action="ask",
                requires_human_confirm=True,
                result={},
                error_code=None,
            )

    observation = execute_react_action(
        {"agent_name": "general", "user_role": "admin"},
        {
            "tool": "readonly_sql_query",
            "args": {"sql": "select id from user_accounts", "max_rows": 10},
        },
        AskGateway(),
    )

    assert observation["tool_name"] == "readonly_sql_query"
    assert observation["status"] == "requires_human_confirm"
    assert observation["permission_action"] == "ask"
    assert observation["requires_human_confirm"] is True


def test_executor_react_step_returns_report_and_trace_for_retrieval() -> None:
    def fake_tool_caller(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        if tool_name == "deepresearch_retrieval":
            return MCPToolResult(
                tool_name=tool_name,
                payload=payload,
                status="success",
                result={
                    "retrieved_context": [{"title": "Workflow", "citation": "README.md:7"}],
                    "research_evidence": [{"citation": "README.md:7", "confidence": 0.8}],
                    "research_rounds": 1,
                    "evidence_score": 0.8,
                    "gaps": [],
                    "conflicts": [],
                    "retrieval_quality": {
                        "status": "sufficient",
                        "evidence_count": 1,
                        "citation_count": 1,
                        "average_confidence": 0.8,
                    },
                },
            )
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={"status": "success", "summary": "knowledge searched"},
        )

    intent = classify_codeagent_intent("SSE progress events executor evidence")
    plan = create_initial_plan(intent, "general")
    update = executor_react_step(
        {
            "user_query": "SSE progress events executor evidence",
            "agent_name": "general",
            "user_role": "admin",
            "intent": intent.intent,
            "normalized_query": intent.normalized_query,
            "retrieval_scopes": intent.retrieval_scopes,
            "task_plan": [step["objective"] for step in plan],
            "plan": plan,
            "executor_reports": [],
            "mcp_tool_calls": [],
            "react_trace": [],
        },
        FakeToolGateway(fake_tool_caller),
    )

    assert update["plan"][0]["status"] == "completed"
    assert update["executor_reports"][0]["status"] == "success"
    assert update["retrieval_quality"]["status"] == "sufficient"
    assert [item["action"]["tool"] for item in update["react_trace"]] == [
        "search_knowledge_base",
        "deepresearch_retrieval",
    ]
