from types import SimpleNamespace

from app.services import codeagent_workflow
from app.services.codeagent_workflow import run_codeagent_workflow, stream_codeagent_workflow_events


class _FakeQwenClient:
    def __init__(self) -> None:
        self.messages: list[list[dict[str, str]]] = []

    def feature_enabled(self, feature_flag: str) -> bool:
        return feature_flag == "qwen_enable_writer"

    def chat(self, *, messages: list[dict[str, str]], temperature: float | None = None) -> SimpleNamespace:
        self.messages.append(messages)
        return SimpleNamespace(content="404 Not Found \u8868\u793a\u8bf7\u6c42\u7684\u8d44\u6e90\u4e0d\u5b58\u5728\u6216\u8def\u7531\u6ca1\u6709\u5339\u914d\u3002")


def test_general_knowledge_question_bypasses_retrieval_gate(monkeypatch) -> None:
    fake_client = _FakeQwenClient()
    monkeypatch.setattr(codeagent_workflow, "get_qwen_client", lambda: fake_client)

    result = run_codeagent_workflow("404not found\u662f\u4ec0\u4e48\u610f\u601d", "interviewer")

    assert result["status"] == "answer_generated"
    assert result["intent"] == "general_knowledge"
    assert result["route_type"] == "direct_llm"
    assert result["retrieval_quality"]["status"] == "not_required"
    assert result["research_rounds"] == 0
    assert result["gaps"] == []
    assert result["tool_results"] == []
    assert result["mcp_tool_calls"] == []
    assert result["agents"] == ["planner", "direct_llm"]
    assert "404 Not Found" in result["final_report"]
    assert fake_client.messages


def test_status_code_meaning_with_negated_project_context_bypasses_retrieval_gate(monkeypatch) -> None:
    fake_client = _FakeQwenClient()
    monkeypatch.setattr(codeagent_workflow, "get_qwen_client", lambda: fake_client)

    result = run_codeagent_workflow(
        "\u6211\u53ea\u662f\u60f3\u77e5\u9053\u63a5\u53e3\u62a5\u9519404\u7684\u542b\u4e49\uff0c"
        "\u4e0d\u662f\u8981\u6392\u67e5\u672c\u9879\u76ee",
        "interviewer",
    )

    assert result["status"] == "answer_generated"
    assert result["intent"] == "general_knowledge"
    assert result["route_type"] == "direct_llm"
    assert result["retrieval_quality"]["status"] == "not_required"
    assert result["gaps"] == []
    assert "404 Not Found" in result["final_report"]


def test_general_knowledge_stream_generates_answer_without_failed_gate(monkeypatch) -> None:
    fake_client = _FakeQwenClient()
    monkeypatch.setattr(codeagent_workflow, "get_qwen_client", lambda: fake_client)

    events = list(stream_codeagent_workflow_events("404not found\u662f\u4ec0\u4e48\u610f\u601d", "interviewer"))
    event_names = [event["event"] for event in events]

    assert "failed" not in event_names
    assert "intent_routed" in event_names
    assert "context_retrieved" not in event_names
    assert "answer_generated" in event_names
    assert event_names[-1] == "completed"
    assert events[-1]["result"]["route_type"] == "direct_llm"
    assert events[-1]["result"]["retrieval_quality"]["status"] == "not_required"
    assert events[-1]["result"]["agents"] == ["planner", "direct_llm"]


def test_workflow_returns_reflection_review_and_tool_results() -> None:
    result = run_codeagent_workflow(
        "select id username from user_accounts readonly sql evidence codeagent_tool_runtime sql_tool_policy",
        "interviewer",
    )

    assert result["risk_level"] == "medium"
    assert result["route_type"] == "plan_executor"
    assert 0 < result["confidence"] <= 1
    assert result["status"] == "human_confirm_required"
    assert result["planner_decision"]["action"] == "human_confirm_required"
    assert result["mcp_tool_calls"]
    assert any(item["tool_name"] == "search_knowledge_base" for item in result["mcp_tool_calls"])
    readonly_sql = next(item for item in result["tool_results"] if item["tool"] == "readonly_sql_query")
    assert readonly_sql["status"] == "requires_human_confirm"
    assert readonly_sql["requires_human_confirm"] is True
    assert result["executor_reports"]
    assert result["react_trace"]
    assert result["final_report"] == ""


def test_workflow_stream_events_show_resume_sse_stages() -> None:
    events = list(
        stream_codeagent_workflow_events(
            "select id username from user_accounts readonly sql evidence codeagent_tool_runtime sql_tool_policy",
            "interviewer",
        )
    )
    event_names = [event["event"] for event in events]

    assert event_names[0] == "workflow_started"
    assert "intent_routed" in event_names
    assert "intent_recognized" in event_names
    assert "mcp_tool_call_started" in event_names
    assert "mcp_tool_call_completed" in event_names
    assert "context_retrieved" in event_names
    assert "plan_created" in event_names
    assert "plan_step_started" in event_names
    assert "react_thought_recorded" in event_names
    assert "react_action_started" in event_names
    assert "react_observation_received" in event_names
    assert "executor_reported" in event_names
    assert event_names[-1] == "human_confirm_required"


def test_reviewer_agent_denies_log_and_sql_tools() -> None:
    result = run_codeagent_workflow(
        "接口 /api/v1/code-agent/tasks 报错 422，select id from user_accounts",
        "interviewer",
        agent_name="reviewer",
    )

    assert result["agent"]["name"] == "reviewer"
    assert result["status"] == "execution_blocked"
    blocked_tools = {
        item["tool"]: item for item in result["tool_results"] if item["permission_action"] == "deny"
    }
    assert blocked_tools["error_code_query"]["status"] == "permission_denied"
    assert result["planner_decision"]["action"] == "block_due_to_missing_evidence"


def test_workflow_applies_user_role_to_tool_permissions() -> None:
    result = run_codeagent_workflow(
        "select id username from user_accounts readonly sql evidence codeagent_tool_runtime sql_tool_policy",
        "interviewer",
        agent_name="general",
        user_role="developer",
    )

    decisions = {item["tool"]: item for item in result["tool_results"]}

    assert decisions["readonly_sql_query"]["permission_action"] == "deny"
    assert decisions["readonly_sql_query"]["status"] == "permission_denied"
    assert "Role developer" in decisions["readonly_sql_query"]["permission_reason"]


def test_workflow_allows_dba_sql_as_human_confirm() -> None:
    result = run_codeagent_workflow(
        "select id username from user_accounts readonly sql evidence codeagent_tool_runtime sql_tool_policy",
        "interviewer",
        agent_name="sql_analyst",
        user_role="dba",
    )

    decisions = {item["tool"]: item for item in result["tool_results"]}

    assert decisions["readonly_sql_query"]["permission_action"] == "ask"
    assert decisions["readonly_sql_query"]["requires_human_confirm"] is True


def test_workflow_returns_deepresearch_retrieval_quality() -> None:
    result = run_codeagent_workflow("SSE progress events reviewer writer evidence", "interviewer")

    assert result["route_type"] == "plan_executor"
    assert result["research_rounds"] >= 1
    assert result["evidence_score"] > 0
    assert result["retrieval_quality"]["status"] == "sufficient"
    assert result["retrieval_quality"]["evidence_count"] == len(result["research_evidence"])
    assert result["research_evidence"]
    assert all("citation" in item for item in result["research_evidence"])
    assert result["agents"] == ["planner", "executor"]
    assert result["executor_reports"]
    assert result["react_trace"]


def test_deepresearch_retrieval_runs_followup_round_when_evidence_is_sparse() -> None:
    result = run_codeagent_workflow("xqzvnotfoundtoken", "interviewer")

    assert result["research_rounds"] > 1
    assert result["retrieval_quality"]["status"] == "insufficient"
    assert result["gaps"]
    assert result["status"] == "retrieval_blocked"
    assert result["final_report"] == ""
    assert result["tool_results"] == []
    assert any(item["tool_name"] == "search_knowledge_base" for item in result["mcp_tool_calls"])


def test_stream_stops_before_answer_when_deepresearch_evidence_is_insufficient() -> None:
    events = list(stream_codeagent_workflow_events("xqzvnotfoundtoken", "interviewer"))
    event_names = [event["event"] for event in events]

    assert "context_retrieved" in event_names
    assert "answer_generated" not in event_names
    assert event_names[-1] == "failed"
    assert events[-1]["stage"] == "retrieval_gate"
    assert events[-1]["retrieval_quality"]["status"] == "insufficient"


def test_stream_context_event_includes_deepresearch_quality_fields() -> None:
    events = list(stream_codeagent_workflow_events("SSE progress events reviewer writer evidence", "interviewer"))
    context_event = next(event for event in events if event["event"] == "context_retrieved")

    assert context_event["research_rounds"] >= 1
    assert context_event["evidence_count"] >= 1
    assert context_event["evidence_score"] > 0
    assert context_event["retrieval_quality"]["status"] == "sufficient"
    assert "gaps" in context_event
    assert "conflicts" in context_event


def test_plan_executor_stream_emits_plan_and_react_events() -> None:
    events = list(stream_codeagent_workflow_events("SSE progress events reviewer writer evidence", "interviewer"))
    event_names = [event["event"] for event in events]

    assert "plan_created" in event_names
    assert "plan_step_started" in event_names
    assert "react_thought_recorded" in event_names
    assert "react_action_started" in event_names
    assert "react_observation_received" in event_names
    assert "executor_reported" in event_names
    assert "plan_completed" in event_names
    assert "context_retrieved" in event_names
    assert "answer_generated" in event_names
    assert events[-1]["event"] == "completed"
