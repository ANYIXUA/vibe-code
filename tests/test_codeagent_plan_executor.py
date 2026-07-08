from app.services.codeagent_intent import classify_codeagent_intent
from app.services.codeagent_plan_executor import (
    append_executor_report,
    create_initial_plan,
    current_plan_step,
    evaluate_planner_decision,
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


def test_planner_decision_blocks_on_insufficient_retrieval() -> None:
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

    assert decision["action"] == "block_due_to_missing_evidence"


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
