from app.services.codeagent_workflow import run_codeagent_workflow, stream_codeagent_workflow_events


def test_workflow_returns_reflection_review_and_tool_results() -> None:
    result = run_codeagent_workflow(
        "select id username from user_accounts readonly sql evidence codeagent_tool_runtime sql_tool_policy",
        "interviewer",
    )

    assert result["risk_level"] == "medium"
    assert 0 < result["confidence"] <= 1
    assert result["review"]["need_human_confirm"] is True
    assert any(item["tool"] == "readonly_sql_query" for item in result["tool_results"])


def test_workflow_stream_events_show_resume_sse_stages() -> None:
    events = list(
        stream_codeagent_workflow_events(
            "select id username from user_accounts readonly sql evidence codeagent_tool_runtime sql_tool_policy",
            "interviewer",
        )
    )
    event_names = [event["event"] for event in events]

    assert event_names[0] == "workflow_started"
    assert "intent_recognized" in event_names
    assert "context_retrieved" in event_names
    assert "code_analyzed" in event_names
    assert "tool_call_started" in event_names
    assert "tool_call_completed" in event_names
    assert "risk_reviewed" in event_names
    assert "answer_generated" in event_names
    assert event_names[-1] == "completed"


def test_reviewer_agent_denies_log_and_sql_tools() -> None:
    result = run_codeagent_workflow(
        "接口 /api/v1/code-agent/tasks 报错 422，select id from user_accounts",
        "interviewer",
        agent_name="reviewer",
    )

    assert result["agent"]["name"] == "reviewer"
    blocked_tools = {
        item["tool"]: item for item in result["tool_results"] if item["permission_action"] == "deny"
    }
    assert blocked_tools["log_query"]["status"] == "permission_denied"
    assert blocked_tools["readonly_sql_query"]["status"] == "permission_denied"
    assert result["review"]["need_human_confirm"] is False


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

    assert result["research_rounds"] >= 1
    assert result["evidence_score"] > 0
    assert result["retrieval_quality"]["status"] == "sufficient"
    assert result["retrieval_quality"]["evidence_count"] == len(result["research_evidence"])
    assert result["research_evidence"]
    assert all("citation" in item for item in result["research_evidence"])


def test_deepresearch_retrieval_runs_followup_round_when_evidence_is_sparse() -> None:
    result = run_codeagent_workflow("xqzvnotfoundtoken", "interviewer")

    assert result["research_rounds"] > 1
    assert result["retrieval_quality"]["status"] == "insufficient"
    assert result["gaps"]
    assert result["status"] == "retrieval_blocked"
    assert result["final_report"] == ""
    assert result["tool_results"] == []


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
