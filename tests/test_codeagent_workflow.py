from types import SimpleNamespace

from app.services import codeagent_workflow
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_workflow import run_codeagent_workflow, stream_codeagent_workflow_events


class _FakeQwenClient:
    def __init__(self) -> None:
        self.messages: list[list[dict[str, str]]] = []

    def feature_enabled(self, feature_flag: str) -> bool:
        return feature_flag == "qwen_enable_writer"

    def chat(self, *, messages: list[dict[str, str]], temperature: float | None = None) -> SimpleNamespace:
        self.messages.append(messages)
        return SimpleNamespace(content="404 Not Found \u8868\u793a\u8bf7\u6c42\u7684\u8d44\u6e90\u4e0d\u5b58\u5728\u6216\u8def\u7531\u6ca1\u6709\u5339\u914d\u3002")


class _DisabledQwenClient:
    def feature_enabled(self, feature_flag: str) -> bool:
        return False

    def chat(self, *, messages: list[dict[str, str]], temperature: float | None = None) -> SimpleNamespace:
        raise AssertionError("chat should not be called when writer is disabled")


def _patch_ephemeral_gateway(monkeypatch, mcp_client) -> None:
    original = codeagent_workflow._ephemeral_gateway_context

    def factory(**kwargs):
        gateway, task = original(**kwargs)
        gateway.mcp_call = mcp_client
        return gateway, task

    monkeypatch.setattr(codeagent_workflow, "_ephemeral_gateway_context", factory)


def _insufficient_retrieval_mcp_client(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
    if tool_name == "deepresearch_retrieval":
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={
                "retrieved_context": [],
                "research_evidence": [],
                "research_rounds": 3,
                "evidence_score": 0.0,
                "gaps": [
                    "\u6709\u6548\u8bc1\u636e\u4e0d\u8db3\uff1a\u9700\u8981\u81f3\u5c11 3 \u6761\uff0c\u5f53\u524d 0 \u6761\u3002",
                    "\u5f15\u7528\u8986\u76d6\u4e0d\u8db3\uff1a\u9700\u8981\u81f3\u5c11 2 \u4e2a citation\uff0c\u5f53\u524d 0 \u4e2a\u3002",
                ],
                "conflicts": [],
                "retrieval_quality": {
                    "status": "insufficient",
                    "evidence_count": 0,
                    "citation_count": 0,
                    "average_confidence": 0.0,
                    "min_evidence_count": 3,
                    "min_citation_count": 2,
                    "min_average_confidence": 0.55,
                },
            },
        )
    if tool_name == "web_search_engine":
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={
                "status": "success",
                "summary": "No high-confidence external technical result found.",
                "query": payload.get("query"),
                "result_count": 0,
                "max_score": 0.0,
                "results": [],
            },
        )
    if tool_name == "grep_search_pattern":
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={
                "status": "success",
                "summary": "Matched 0 lines in 12 scanned files.",
                "pattern": payload.get("pattern"),
                "match_count": 0,
                "matches": [],
            },
        )
    return MCPToolResult(
        tool_name=tool_name,
        payload=payload,
        status="success",
        result={"status": "success", "summary": "no matching local evidence"},
    )


def _low_context_live_evidence_mcp_client(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
    if tool_name == "deepresearch_retrieval":
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={
                "retrieved_context": [
                    {
                        "title": "Weak rollout note",
                        "citation": "docs/weak-rollout.md:1",
                        "score": 0.58,
                    }
                ],
                "research_evidence": [
                    {
                        "citation": "docs/weak-rollout.md:1",
                        "confidence": 0.58,
                        "supports_query": True,
                    }
                ],
                "research_rounds": 1,
                "evidence_score": 0.58,
                "gaps": ["文档命中弱，需要现场证据交叉验证。"],
                "conflicts": [],
                "retrieval_quality": {
                    "status": "insufficient",
                    "evidence_count": 1,
                    "citation_count": 1,
                    "average_confidence": 0.58,
                },
            },
        )
    if tool_name == "web_search_engine":
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={
                "status": "success",
                "summary": "No high-confidence external technical result found.",
                "query": payload.get("query"),
                "result_count": 0,
                "max_score": 0.0,
                "results": [],
            },
        )
    if tool_name == "grep_search_pattern":
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={
                "status": "success",
                "summary": "Matched 1 line in 12 scanned files.",
                "pattern": payload.get("pattern"),
                "match_count": 1,
                "matches": [
                    {
                        "file_path": "app/services/rollout.py",
                        "line_number": 42,
                        "text": "def rollout_guard():",
                    }
                ],
            },
        )
    return MCPToolResult(
        tool_name=tool_name,
        payload=payload,
        status="success",
        result={"status": "success", "summary": "called through MCP"},
    )


def _low_context_web_hit_mcp_client(calls: list[str]):
    def fake_client(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        calls.append(tool_name)
        if tool_name == "deepresearch_retrieval":
            return MCPToolResult(
                tool_name=tool_name,
                payload=payload,
                status="success",
                result={
                    "retrieved_context": [
                        {
                            "title": "Weak rollout note",
                            "citation": "docs/weak-rollout.md:1",
                            "score": 0.52,
                        }
                    ],
                    "research_evidence": [
                        {
                            "citation": "docs/weak-rollout.md:1",
                            "confidence": 0.52,
                            "supports_query": True,
                        }
                    ],
                    "research_rounds": 1,
                    "evidence_score": 0.52,
                    "gaps": ["内部 RAG 命中弱，需要外部技术资料交叉验证。"],
                    "conflicts": [],
                    "retrieval_quality": {
                        "status": "insufficient",
                        "evidence_count": 1,
                        "citation_count": 1,
                        "average_confidence": 0.52,
                    },
                },
            )
        if tool_name == "web_search_engine":
            return MCPToolResult(
                tool_name=tool_name,
                payload=payload,
                status="success",
                result={
                    "status": "success",
                    "summary": "Found 1 high-confidence external technical result.",
                    "query": payload.get("query"),
                    "result_count": 1,
                    "max_score": 0.88,
                    "results": [
                        {
                            "title": "GitHub issue: rollout concurrency overload",
                            "url": "https://github.com/example/project/issues/42",
                            "snippet": "Same rollout concurrency overload fixed by rate limits and circuit breakers.",
                            "source": "github",
                            "score": 0.88,
                        }
                    ],
                },
            )
        if tool_name in {"grep_search_pattern", "fetch_latest_logs", "log_query"}:
            raise AssertionError("runtime tools must not run when web search is sufficient")
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={"status": "success", "summary": "called through MCP"},
        )

    return fake_client


def test_context_evaluator_marks_low_quality_by_rerank_score() -> None:
    update = codeagent_workflow.context_evaluator_node(
        {
            "retrieved_context": [{"citation": "docs/example.md:1", "score": 0.58}],
            "research_evidence": [{"citation": "docs/example.md:1", "confidence": 0.58}],
            "retrieval_quality": {"status": "insufficient"},
        }
    )

    assert update["rerank_score"] == 0.58
    assert update["context_quality"] == "low"
    assert update["is_hallucination_risk"] is True
    assert update["search_source"] == "internal_rag"
    assert update["retrieval_quality"]["context_quality"] == "low"


def test_context_evaluator_marks_none_when_no_documents() -> None:
    update = codeagent_workflow.context_evaluator_node(
        {
            "retrieved_context": [],
            "research_evidence": [],
            "retrieval_quality": {"status": "insufficient"},
            "evidence_score": 0.88,
        }
    )

    assert update["rerank_score"] == 0.0
    assert update["context_quality"] == "none"
    assert update["is_hallucination_risk"] is True
    assert update["search_source"] == "internal_rag"


def test_context_evaluator_routes_low_rag_to_web_search() -> None:
    update = codeagent_workflow.context_evaluator_node(
        {
            "retrieved_context": [{"citation": "docs/example.md:1", "score": 0.58}],
            "research_evidence": [{"citation": "docs/example.md:1", "confidence": 0.58}],
            "retrieval_quality": {"status": "insufficient"},
        }
    )

    assert codeagent_workflow.route_after_context_evaluator(update) == "web_search"


def test_web_search_node_promotes_relevant_external_result(monkeypatch) -> None:
    def fake_mcp_client(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        assert tool_name == "web_search_engine"
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={
                "status": "success",
                "summary": "Found 1 high-confidence result.",
                "query": payload.get("query"),
                "result_count": 1,
                "max_score": 0.87,
                "results": [
                    {
                        "title": "StackOverflow: FastAPI 422 validation",
                        "url": "https://stackoverflow.com/questions/123",
                        "snippet": "422 means the request body did not match validation rules.",
                        "source": "stackoverflow",
                        "score": 0.87,
                    }
                ],
            },
        )

    gateway, task = codeagent_workflow._ephemeral_gateway_context(
        requested_by="interviewer",
        agent_name="general",
    )
    gateway.mcp_call = fake_mcp_client

    update = codeagent_workflow.web_search_node(
        {
            "user_query": "FastAPI 422 validation",
            "requested_by": task.requested_by,
            "agent_name": task.agent_name,
            "user_role": "admin",
            "task_id": task.id,
            "session_id": task.session_id,
            "tenant_id": task.tenant_id,
            "permission_tags": list(task.permission_tags),
            "tool_gateway": gateway,
            "retrieval_quality": {"status": "insufficient"},
            "context_quality": "low",
            "mcp_tool_calls": [],
        }
    )

    assert update["search_source"] == "web_search"
    assert update["context_quality"] == "high"
    assert update["is_hallucination_risk"] is False
    assert update["web_search_quality"]["status"] == "sufficient"
    assert update["mcp_tool_calls"][0]["tool_name"] == "web_search_engine"


def test_writer_system_prompt_includes_context_quality_constraints() -> None:
    low_prompt = codeagent_workflow.build_writer_system_prompt({"context_quality": "low"})
    none_prompt = codeagent_workflow.build_writer_system_prompt({"context_quality": "none"})

    assert "免责声明/风险提示" in low_prompt
    assert "加倍通过代码 Grep 和日志工具" in low_prompt
    assert "内部知识库完全没有关于此问题的文档支持" in none_prompt
    assert "一键转人工或呼叫专家" in none_prompt
    assert "Do not claim tests passed" in low_prompt
    assert "Root-cause claims require evidence refs" in low_prompt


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
    result = run_codeagent_workflow("SSE progress events executor evidence", "interviewer")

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


def test_deepresearch_retrieval_returns_low_confidence_report_when_evidence_is_sparse(monkeypatch) -> None:
    monkeypatch.setattr(codeagent_workflow, "get_qwen_client", lambda: _DisabledQwenClient())
    _patch_ephemeral_gateway(monkeypatch, _insufficient_retrieval_mcp_client)

    result = run_codeagent_workflow("\u7070\u5ea6\u4e0a\u7ebf\u540e\u625b\u4e0d\u4f4f\u5e76\u53d1\u600e\u4e48\u529e", "interviewer")

    assert result["research_rounds"] > 1
    assert result["retrieval_quality"]["status"] == "insufficient"
    assert result["context_quality"] == "none"
    assert result["is_hallucination_risk"] is True
    assert result["search_source"] == "runtime_tools"
    assert result["gaps"]
    assert result["status"] == "answer_generated"
    assert result["confidence"] < 0.7
    assert result["refusal_response"]["reason_code"] == "NO_CONTEXT_AND_NO_LIVE_EVIDENCE"
    assert "\u4e00\u952e\u8f6c\u4eba\u5de5\u6216\u547c\u53eb\u4e13\u5bb6" in result["final_report"]
    assert any(item["tool_name"] == "web_search_engine" for item in result["mcp_tool_calls"])
    assert any(item["tool_name"] == "grep_search_pattern" for item in result["mcp_tool_calls"])
    assert any(item["tool_name"] == "search_knowledge_base" for item in result["mcp_tool_calls"])


def test_low_rag_context_uses_web_search_before_runtime_tools(monkeypatch) -> None:
    monkeypatch.setattr(codeagent_workflow, "get_qwen_client", lambda: _DisabledQwenClient())
    calls: list[str] = []
    _patch_ephemeral_gateway(monkeypatch, _low_context_web_hit_mcp_client(calls))

    result = run_codeagent_workflow("文档说明灰度上线并发保护策略", "interviewer", user_role="user")

    assert result["status"] == "answer_generated"
    assert result["search_source"] == "web_search"
    assert result["context_quality"] == "high"
    assert result["rerank_score"] == 0.52
    assert result["is_hallucination_risk"] is False
    assert result["web_search_quality"]["status"] == "sufficient"
    assert "web_search_engine" in calls
    assert "grep_search_pattern" not in calls
    assert "fetch_latest_logs" not in calls
    assert result["refusal_response"] == {}
    assert "GitHub issue: rollout concurrency overload" in result["final_report"]


def test_web_search_failure_triggers_runtime_exploration(monkeypatch) -> None:
    monkeypatch.setattr(codeagent_workflow, "get_qwen_client", lambda: _DisabledQwenClient())
    _patch_ephemeral_gateway(monkeypatch, _low_context_live_evidence_mcp_client)

    result = run_codeagent_workflow("文档说明灰度上线并发保护策略", "interviewer", user_role="user")

    assert result["status"] == "answer_generated"
    assert result["search_source"] == "runtime_tools"
    assert result["context_quality"] == "low"
    assert result["web_search_quality"]["status"] == "insufficient"
    assert "grep_search_pattern" in [item["tool_name"] for item in result["mcp_tool_calls"]]
    assert result["refusal_response"] == {}
    assert "免责声明/风险提示" in result["final_report"]
    assert "app/services/rollout.py:42" in result["final_report"]


def test_stream_completes_with_disclosure_when_deepresearch_evidence_is_insufficient(monkeypatch) -> None:
    monkeypatch.setattr(codeagent_workflow, "get_qwen_client", lambda: _DisabledQwenClient())
    _patch_ephemeral_gateway(monkeypatch, _insufficient_retrieval_mcp_client)

    events = list(stream_codeagent_workflow_events("\u7070\u5ea6\u4e0a\u7ebf\u540e\u625b\u4e0d\u4f4f\u5e76\u53d1\u600e\u4e48\u529e", "interviewer"))
    event_names = [event["event"] for event in events]

    assert "context_retrieved" in event_names
    assert "context_evaluated" in event_names
    assert "web_search_started" in event_names
    assert "web_search_completed" in event_names
    assert "runtime_exploration_started" in event_names
    assert "evidence_insufficient" in event_names
    assert "failed" not in event_names
    assert "answer_generated" in event_names
    assert event_names[-1] == "completed"
    warning = next(event for event in events if event["event"] == "evidence_insufficient")
    assert warning["stage"] == "retrieval_gate"
    assert warning["retrieval_quality"]["status"] == "insufficient"
    assert warning["context_quality"] == "none"
    assert events[-1]["result"]["retrieval_quality"]["status"] == "insufficient"
    assert events[-1]["result"]["context_quality"] == "none"
    assert events[-1]["result"]["search_source"] == "runtime_tools"
    assert events[-1]["result"]["confidence"] < 0.7


def test_stream_context_event_includes_deepresearch_quality_fields() -> None:
    events = list(stream_codeagent_workflow_events("SSE progress events executor evidence", "interviewer"))
    context_event = next(event for event in events if event["event"] == "context_retrieved")

    assert context_event["research_rounds"] >= 1
    assert context_event["evidence_count"] >= 1
    assert context_event["evidence_score"] > 0
    assert context_event["retrieval_quality"]["status"] == "sufficient"
    assert "gaps" in context_event
    assert "conflicts" in context_event


def test_plan_executor_stream_emits_plan_and_react_events() -> None:
    events = list(stream_codeagent_workflow_events("SSE progress events executor evidence", "interviewer"))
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
