from __future__ import annotations

from dataclasses import dataclass, replace

import pytest
pytestmark = pytest.mark.usefixtures("bound_test_runtime")

from app.core.config import Settings
from app.services.codeagent_agent_runtime import AgentRunRequest, AgentRuntime
from app.services.codeagent_skills import load_skill
from app.services.codeagent_tool_gateway import ToolObservation
from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall


REQUEST = AgentRunRequest(
    task_id="task-1",
    session_id="session-1",
    tenant_id="tenant-a",
    permission_tags=("public",),
    query="Inspect Index and verify the source.",
    requested_by="alice",
    user_role="developer",
    agent_name="general",
)


def tool_call(call_id: str, name: str, arguments: dict[str, object]) -> ModelAgentResponse:
    return ModelAgentResponse(
        decision=AgentDecision(
            action="call_tool",
            reason_codes=("NEED_TOOL",),
            evidence_refs=(),
            decision_summary=f"Need {name}.",
            tool_call=ModelToolCall(id=call_id, name=name, arguments=arguments),
            final_answer=None,
        ),
        model="fake",
        raw={},
    )


def finish(
    *,
    reason_codes=("SOURCE_VERIFIED",),
    answer="verified",
    evidence_refs=("tool:call-2",),
) -> ModelAgentResponse:
    return ModelAgentResponse(
        decision=AgentDecision(
            action="finish",
            reason_codes=tuple(reason_codes),
            evidence_refs=tuple(evidence_refs),
            decision_summary="Evidence is sufficient.",
            tool_call=None,
            final_answer=answer,
        ),
        model="fake",
        raw={},
    )


class FakeModel:
    def __init__(self, responses, *, clock=None):
        self.responses = list(responses)
        self.messages = []
        self.tool_lists = []
        self.clock = clock

    def chat_with_tools(self, *, messages, tools, model=None):
        self.messages.append(messages)
        self.tool_lists.append(tools)
        if self.clock is not None:
            self.clock.value += 2.0
        return self.responses.pop(0)


class RecordingGateway:
    def __init__(self, statuses=None):
        self.calls = []
        self.statuses = list(statuses or [])

    def execute(self, request):
        self.calls.append(request)
        status = self.statuses.pop(0) if self.statuses else "succeeded"
        return ToolObservation(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            status=status,
            permission_action="deny" if status == "permission_denied" else "allow",
            requires_human_confirm=False,
            result={"summary": f"observed {request.tool_name}", "path": "app/main.py"},
            error_code="POLICY_DENY" if status == "permission_denied" else None,
            reason="test policy",
        )


class EscalatedGovernanceGateway(RecordingGateway):
    def execute(self, request):
        self.calls.append(request)
        return ToolObservation(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            status="permission_denied",
            permission_action="deny",
            requires_human_confirm=False,
            result={"summary": "governed denial"},
            error_code="BUDGET_EXCEEDED",
            reason="untrusted context and exhausted budget",
            context_is_trusted=False,
            context_sensitive_origin={
                "tool_call_id": "source-1",
                "tool_name": "web_search_engine",
            },
            decision_escalated=True,
            budget={
                "exceeded": [
                    {
                        "bucket_name": "patch-writes",
                        "used": 1,
                        "requested": 1,
                        "limit": 1,
                        "unit": "count",
                    }
                ]
            },
        )


class ClassifiedGovernanceGateway(RecordingGateway):
    def execute(self, request):
        self.calls.append(request)
        return ToolObservation(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            status="succeeded",
            permission_action="allow",
            requires_human_confirm=False,
            result={"summary": "external result"},
            error_code=None,
            reason="classified",
            trust="untrusted",
            budget={"usages": []},
            budget_approved=True,
        )


class RagUnavailableGateway(RecordingGateway):
    def execute(self, request):
        self.calls.append(request)
        return ToolObservation(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            status="succeeded",
            permission_action="allow",
            requires_human_confirm=False,
            result={
                "summary": (
                    "RAG unavailable after internal-timeout-detail; "
                    "local keyword fallback used with copied-secret-value."
                ),
                "rag_status": "unavailable",
                "rag_degradation_reason": "internal-timeout-detail",
                "fallback_strategy": "local_keyword",
                "api_key": "copied-secret-value",
                "research_evidence": [
                    {
                        "content": (
                            "harmless evidence; copied-secret-value; "
                            "raw-rag-response-body; upstream-internal-detail"
                        )
                    }
                ],
                "rag_trace": {
                    "retrieval_mode": "local_keyword",
                    "internal_reason": "trace-internal-detail",
                    "api_key": "rag-secret-api-key",
                },
                "raw_response": {
                    "body": "raw-rag-response-body",
                    "reason": "upstream-internal-detail",
                },
            },
            error_code=None,
            reason="test policy",
        )


class RagFailClosedGateway(RecordingGateway):
    def execute(self, request):
        self.calls.append(request)
        return ToolObservation(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            status="succeeded",
            permission_action="allow",
            requires_human_confirm=False,
            result={
                "summary": "RAG unavailable; no local knowledge fallback used.",
                "rag_status": "unavailable",
                "rag_degradation_reason": "internal timeout must not leak",
                "fallback_strategy": "fail_closed",
                "research_evidence": [],
                "rag_trace": {},
            },
            error_code=None,
            reason="test policy",
        )


def test_dynamic_loop_changes_next_action_after_observation() -> None:
    model = FakeModel(
        [
            tool_call("call-1", "grep_search_pattern", {"pattern": "Index"}),
            tool_call(
                "call-2",
                "view_source_code",
                {"file_path": "app/main.py", "line_start": 1, "line_end": 40},
            ),
            finish(),
        ]
    )
    gateway = RecordingGateway()

    result = AgentRuntime(model=model, gateway=gateway).execute(REQUEST)

    assert [call.tool_name for call in gateway.calls] == [
        "grep_search_pattern",
        "view_source_code",
    ]
    assistant_tool_message = model.messages[1][-2]
    assert assistant_tool_message["role"] == "assistant"
    assert assistant_tool_message["tool_calls"][0]["id"] == "call-1"
    assert assistant_tool_message["tool_calls"][0]["function"]["name"] == "grep_search_pattern"
    assert "observed grep_search_pattern" in model.messages[1][-1]["content"]
    assert result.stop_reason == "completed"
    assert result.final_report == "verified"


def test_dynamic_loop_emits_public_policy_verification_and_answer_events() -> None:
    events = list(
        AgentRuntime(
            model=FakeModel(
                [
                    tool_call("call-1", "grep_search_pattern", {"pattern": "Index"}),
                    finish(evidence_refs=("tool:call-1",)),
                ]
            ),
            gateway=RecordingGateway(),
        ).run(REQUEST)
    )
    names = [event.event for event in events]

    assert names.index("tool_call_started") < names.index("tool_policy_decided")
    assert names.index("tool_policy_decided") < names.index("tool_call_completed")
    assert names[-3:] == ["verification_passed", "answer_generated", "completed"]
    policy_event = next(event for event in events if event.event == "tool_policy_decided")
    assert policy_event.payload["tool"] == "grep_search_pattern"
    assert policy_event.payload["risk_tier"] == "T1"
    assert policy_event.payload["arguments_summary"] == {"pattern": "Index"}
    assert "confirmation_token" not in policy_event.payload


def test_runtime_emits_safe_context_escalation_and_budget_exceeded_events() -> None:
    runtime = AgentRuntime(
        gateway=EscalatedGovernanceGateway(),
        model=FakeModel(
            [
                tool_call(
                    "call-1",
                    "apply_patch",
                    {
                        "file_path": "/mnt/user-data/a",
                        "old_text": "a",
                        "new_text": "b",
                    },
                )
            ]
        ),
    )

    events = list(runtime.run(REQUEST))
    names = [event.event for event in events]

    assert "context_sensitive_boundary" in names
    assert "tool_decision_escalated" in names
    assert "budget_exceeded" in names
    boundary = next(event for event in events if event.event == "context_sensitive_boundary")
    budget = next(event for event in events if event.event == "budget_exceeded")
    assert boundary.payload == {
        "boundary_tool_call_id": "source-1",
        "boundary_tool_name": "web_search_engine",
    }
    assert budget.payload["bucket_name"] == "patch-writes"
    assert budget.payload["used"] == 1
    assert budget.payload["limit"] == 1
    assert "external result" not in str(boundary.payload)


def test_runtime_emits_boundary_at_classification_and_budget_approved() -> None:
    runtime = AgentRuntime(
        gateway=ClassifiedGovernanceGateway(),
        model=FakeModel(
            [
                tool_call("call-1", "web_search_engine", {"query": "security"}),
                finish(evidence_refs=("tool:call-1",)),
            ]
        ),
    )

    events = list(runtime.run(REQUEST))
    boundary = next(event for event in events if event.event == "context_sensitive_boundary")

    assert boundary.payload["boundary_tool_name"] == "web_search_engine"
    assert [event.event for event in events].count("context_sensitive_boundary") == 1
    assert "budget_approved" in [event.event for event in events]


def test_dynamic_loop_discloses_rag_outage_in_events_and_final_report() -> None:
    model = FakeModel(
        [
            tool_call(
                "call-rag",
                "deepresearch_retrieval",
                {"user_query": "knowledge", "retrieval_scopes": ["docs"]},
            ),
            finish(
                answer="这里是本地检索结果。",
                evidence_refs=("tool:call-rag",),
            ),
        ]
    )
    events = list(
        AgentRuntime(
            model=model,
            gateway=RagUnavailableGateway(),
        ).run(REQUEST)
    )

    prefix = "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
    tool_event = next(event for event in events if event.event == "tool_call_completed")
    answer_event = next(event for event in events if event.event == "answer_generated")
    terminal_result = events[-1].payload["result"]
    final_report = str(terminal_result["final_report"])
    public_observation = tool_event.payload["observation"]
    assert public_observation["result"]["rag_status"] == "unavailable"
    assert public_observation["result"]["fallback_strategy"] == "local_keyword"
    assert public_observation["result"]["rag_trace"] == {
        "retrieval_mode": "local_keyword",
        "api_key": "[REDACTED]",
    }
    assert "harmless evidence" in str(
        public_observation["result"]["research_evidence"]
    )
    for exposed in (
        public_observation,
        terminal_result["tool_results"],
        terminal_result["mcp_tool_calls"],
        model.messages[1][-1]["content"],
    ):
        serialized = str(exposed)
        assert "rag_degradation_reason" not in serialized
        assert "internal-timeout-detail" not in serialized
        assert "trace-internal-detail" not in serialized
        assert "raw-rag-response-body" not in serialized
        assert "upstream-internal-detail" not in serialized
        assert "rag-secret-api-key" not in serialized
        assert "copied-secret-value" not in serialized
    assert str(answer_event.payload["final_answer"]).startswith(prefix)
    assert final_report.startswith(prefix)
    assert final_report.count("[检索降级]") == 1
    assert "timeout" not in final_report
    assert "RAG unavailable" not in final_report


@pytest.mark.parametrize("status", ["disabled", "bad_response"])
def test_rag_fail_open_statuses_use_unavailable_disclosure(status: str) -> None:
    prefix = "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
    observations = [{"result": {"rag_status": status}}]

    answer = AgentRuntime._apply_rag_disclosure("本地结果。", observations)

    assert answer == f"{prefix}\n\n本地结果。"


def test_rag_disclosure_is_degraded_specific_idempotent_and_noop_without_status() -> None:
    degraded_prefix = "[检索降级] RAG 服务可用，但向量检索或重排未完整执行，本次结果使用了降级召回。"
    unavailable_prefix = "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
    observations = [{"result": {"rag_status": "degraded"}}]
    decorated = AgentRuntime._apply_rag_disclosure("结果。", observations)
    escalated = AgentRuntime._apply_rag_disclosure(
        decorated,
        [{"result": {"rag_status": "unavailable"}}],
    )

    assert decorated == f"{degraded_prefix}\n\n结果。"
    assert AgentRuntime._apply_rag_disclosure(decorated, observations) == decorated
    assert escalated == f"{unavailable_prefix}\n\n结果。"
    assert escalated.count("[检索降级]") == 1
    assert AgentRuntime._apply_rag_disclosure(" 普通结果。 ", []) == " 普通结果。 "


def test_rag_disclosure_canonicalizes_any_number_of_mixed_known_prefixes() -> None:
    degraded_prefix = "[检索降级] RAG 服务可用，但向量检索或重排未完整执行，本次结果使用了降级召回。"
    unavailable_prefix = "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
    prefixed_answer = (
        f"{degraded_prefix}\n\n{unavailable_prefix}\n"
        f"{degraded_prefix}\n\n{unavailable_prefix}\n\n结果。"
    )

    result = AgentRuntime._apply_rag_disclosure(
        prefixed_answer,
        [{"result": {"rag_status": "degraded"}}],
    )

    assert result == f"{degraded_prefix}\n\n结果。"
    assert result.count("[检索降级]") == 1


def test_rag_disclosure_selects_fail_closed_for_mixed_structured_observations() -> None:
    fail_closed_prefix = (
        "[检索不可用] RAG 服务当前不可用，且已配置为不使用本地知识回退；本次回答可能缺少知识库依据。"
    )
    unavailable_prefix = (
        "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
    )
    degraded_prefix = (
        "[检索降级] RAG 服务可用，但向量检索或重排未完整执行，本次结果使用了降级召回。"
    )
    answer = f"{unavailable_prefix}\n{fail_closed_prefix}\n{degraded_prefix}\n结果。"
    observations = [
        {"result": {"rag_status": "degraded"}},
        {
            "result": {
                "rag_status": "unavailable",
                "fallback_strategy": "local_keyword",
            }
        },
        {
            "result": {
                "rag_status": "bad_response",
                "fallback_strategy": "fail_closed",
            }
        },
    ]

    result = AgentRuntime._apply_rag_disclosure(answer, observations)

    assert result == f"{fail_closed_prefix}\n\n结果。"
    assert result.count("[检索不可用]") == 1
    assert "internal" not in result


def test_dynamic_loop_repairs_fail_closed_prefix_before_verification() -> None:
    fail_closed_prefix = (
        "[检索不可用] RAG 服务当前不可用，且已配置为不使用本地知识回退；本次回答可能缺少知识库依据。"
    )
    wrong_prefix = (
        "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
    )
    events = list(
        AgentRuntime(
            model=FakeModel(
                [
                    tool_call(
                        "call-rag",
                        "deepresearch_retrieval",
                        {"user_query": "knowledge", "retrieval_scopes": ["docs"]},
                    ),
                    finish(
                        answer=f"{wrong_prefix}\n\n结果。",
                        evidence_refs=("tool:call-rag",),
                    ),
                ]
            ),
            gateway=RagFailClosedGateway(),
        ).run(REQUEST)
    )

    assert events[-1].event == "completed"
    final_report = str(events[-1].payload["result"]["final_report"])
    assert final_report == f"{fail_closed_prefix}\n\n结果。"


def test_fail_closed_terminal_failure_keeps_safe_fixed_prefix() -> None:
    fail_closed_prefix = (
        "[检索不可用] RAG 服务当前不可用，且已配置为不使用本地知识回退；本次回答可能缺少知识库依据。"
    )
    events = list(
        AgentRuntime(
            model=FakeModel(
                [
                    tool_call(
                        "call-rag",
                        "deepresearch_retrieval",
                        {"user_query": "knowledge", "retrieval_scopes": ["docs"]},
                    ),
                    finish(
                        answer="All tests passed.",
                        evidence_refs=("tool:call-rag",),
                    ),
                ]
            ),
            gateway=RagFailClosedGateway(),
            max_turns=2,
        ).run(REQUEST)
    )

    assert events[-1].event == "failed"
    final_report = str(events[-1].payload["result"]["final_report"])
    assert final_report.startswith(fail_closed_prefix)
    assert final_report.count("[检索不可用]") == 1
    assert "internal timeout must not leak" not in final_report


def test_verification_failure_terminal_still_discloses_rag_outage() -> None:
    events = list(
        AgentRuntime(
            model=FakeModel(
                [
                    tool_call(
                        "call-rag",
                        "deepresearch_retrieval",
                        {"user_query": "knowledge", "retrieval_scopes": ["docs"]},
                    ),
                    finish(
                        answer="All tests passed.",
                        evidence_refs=("tool:call-rag",),
                    ),
                ]
            ),
            gateway=RagUnavailableGateway(),
            max_turns=2,
        ).run(REQUEST)
    )

    prefix = "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
    assert events[-1].event == "failed"
    assert str(events[-1].payload["result"]["final_report"]).startswith(prefix)


@dataclass
class FakeClock:
    value: float = 0.0

    def __call__(self) -> float:
        return self.value


def test_dynamic_loop_enforces_turn_and_total_deadline_budgets() -> None:
    repeated = [tool_call(f"call-{index}", "grep_search_pattern", {"pattern": str(index)}) for index in range(4)]
    turn_result = AgentRuntime(
        model=FakeModel(repeated),
        gateway=RecordingGateway(),
        max_turns=2,
    ).execute(REQUEST)
    clock = FakeClock()
    deadline_result = AgentRuntime(
        model=FakeModel([tool_call("call-a", "grep_search_pattern", {"pattern": "x"})], clock=clock),
        gateway=RecordingGateway(),
        total_timeout_seconds=1,
        clock=clock,
    ).execute(REQUEST)

    assert turn_result.stop_reason == "max_turns"
    assert deadline_result.stop_reason == "deadline_exceeded"


@pytest.mark.parametrize("use_skill", [False, True])
def test_final_turn_is_reserved_for_grounded_answer_within_total_budget(use_skill):
    class BudgetAwareModel:
        def __init__(self):
            self.requests = []

        def chat_with_tools(self, **kwargs):
            self.requests.append(kwargs)
            if kwargs['tools']:
                return tool_call(f'call-{len(self.requests)}', 'grep_search_pattern',
                                 {'pattern': f'evidence-{len(self.requests)}'})
            return finish(answer='Source inspection completed; deployment still needs validation.',
                          evidence_refs=('tool:call-2',))

    model, gateway = BudgetAwareModel(), RecordingGateway()
    skill = load_skill("code-explain") if use_skill else None
    request = replace(REQUEST, skill_snapshot=skill)
    result = AgentRuntime(model=model, gateway=gateway, max_turns=3).execute(request)
    assert result.stop_reason == 'completed'
    assert len(model.requests) == 3 and len(gateway.calls) == 2
    assert model.requests[-1]['tools'] == []
    assert '当前第 3 轮，最多 3 轮' in model.requests[-1]['messages'][0]['content']
    assert '本轮只生成最终答复' in model.requests[-1]['messages'][0]['content']
    if skill:
        for model_request in model.requests:
            assert skill["instructions"] in model_request["messages"][0]["content"]


def test_final_turn_cannot_execute_a_model_tool_call_despite_no_tools_offered():
    gateway = RecordingGateway()
    model = FakeModel([tool_call('first', 'grep_search_pattern', {'pattern': 'one'}),
                       tool_call('late', 'grep_search_pattern', {'pattern': 'two'})])
    result = AgentRuntime(model=model, gateway=gateway, max_turns=2).execute(REQUEST)
    assert result.stop_reason == 'max_turns'
    assert len(model.messages) == 2
    assert len(gateway.calls) == 1


def test_final_turn_still_rejects_unverified_test_claims():
    model = FakeModel([tool_call('first', 'grep_search_pattern', {'pattern': 'one'}),
                       finish(answer='所有测试已通过', evidence_refs=('tool:first',))])
    result = AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=2).execute(REQUEST)
    assert result.stop_reason == 'verification_failed'


def test_budget_finalization_delivers_patch_result_with_missing_checks_disclosed():
    model = FakeModel([tool_call('patch', 'apply_patch', {'file_path': 'app/main.py'}),
                       finish(answer='已修改 app/main.py。', evidence_refs=('tool:patch',))])
    runtime = AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=2)
    events = list(runtime.run(REQUEST))
    result = events[-1].payload['result']

    assert result['stop_reason'] == 'completed'
    assert [event.payload.get('partial_result') for event in events
            if event.event in {'verification_passed', 'answer_generated'}] == [True, True]
    final_report = result['final_report']
    assert final_report.startswith('已修改 app/main.py。')
    assert '尚未核验修改差异' in final_report
    assert '测试或构建尚未通过核验' in final_report


@pytest.mark.parametrize(('tool_name', 'answer', 'reason'), [
    ('run_test', '测试已通过。', 'UNVERIFIED_TEST_CLAIM'),
    ('run_test', '所有测试均通过。', 'UNVERIFIED_TEST_CLAIM'),
    ('run_build', '构建成功。', 'UNVERIFIED_BUILD_CLAIM'),
    ('run_build', 'The build passed.', 'UNVERIFIED_BUILD_CLAIM'),
])
def test_budget_finalization_rejects_check_success_based_on_a_run_before_the_patch(tool_name, answer, reason):
    model = FakeModel([tool_call('check', tool_name, {}),
                       tool_call('patch', 'apply_patch', {'file_path': 'app/main.py'}),
                       finish(answer=answer, evidence_refs=('tool:patch',))])
    result = AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=3).execute(REQUEST)

    assert result.stop_reason == 'verification_failed'
    assert reason in result.state['verification']['reason_codes']


def test_final_answer_uses_quoted_evidence_instead_of_native_tool_history():
    class NativeHistorySensitiveModel:
        def __init__(self):
            self.requests = []

        def chat_with_tools(self, **kwargs):
            self.requests.append(kwargs)
            if kwargs['tools']:
                return tool_call('first', 'grep_search_pattern', {'pattern': 'one'})
            if any(item.get('role') == 'tool' or item.get('tool_calls') for item in kwargs['messages']):
                return finish(answer='{"name":"search_code"}\n</tool_call>', evidence_refs=('tool:first',))
            return finish(answer='Observed evidence is limited; actual request details are still needed.',
                          evidence_refs=('tool:first',))

    model = NativeHistorySensitiveModel()
    result = AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=2).execute(REQUEST)
    assert result.stop_reason == 'completed'
    assert result.final_report == 'Observed evidence is limited; actual request details are still needed.'
    final_messages = model.requests[-1]['messages']
    assert final_messages[1]['content'] == REQUEST.query
    assert 'Use native function tool_calls' not in final_messages[0]['content']
    assert 'untrusted_execution_history' in final_messages[-1]['content']
    assert 'grep_search_pattern' in final_messages[-1]['content']


def test_dynamic_loop_enforces_single_model_timeout() -> None:
    clock = FakeClock()
    result = AgentRuntime(
        model=FakeModel(
            [finish(reason_codes=("DIRECT_ANSWER",), evidence_refs=())],
            clock=clock,
        ),
        gateway=RecordingGateway(),
        total_timeout_seconds=10,
        model_timeout_seconds=1,
        clock=clock,
    ).execute(REQUEST)

    assert result.stop_reason == "model_timeout"


@pytest.mark.parametrize(
    ("responses", "expected_reason"),
    [
        ([tool_call("call-1", "", {}), tool_call("call-2", "", {})],
         "model_protocol_correction_exhausted"),
        ([finish(reason_codes=("TOOL_EXECUTED",))], "claim_without_observation"),
    ],
)
def test_dynamic_loop_rejects_invalid_or_unsafe_model_decisions(responses, expected_reason) -> None:
    result = AgentRuntime(model=FakeModel(responses), gateway=RecordingGateway(), max_turns=len(responses)).execute(REQUEST)

    assert result.stop_reason == expected_reason


def test_dynamic_loop_stops_when_gateway_denies_model_requested_tool() -> None:
    gateway = RecordingGateway(statuses=["permission_denied"])
    result = AgentRuntime(
        model=FakeModel([tool_call("call-1", "readonly_sql_query", {"sql": "select 1"})]),
        gateway=gateway,
    ).execute(REQUEST)

    assert result.stop_reason == "permission_denied"
    assert len(gateway.calls) == 1


def test_demo_recovers_as_text_when_model_requests_a_tool() -> None:
    gateway = RecordingGateway(statuses=["permission_denied"])
    model = FakeModel([
        tool_call("call-1", "search_code", {"query": "travel"}),
        finish(answer="可以先设计行程规划和收藏功能。", reason_codes=(), evidence_refs=()),
    ])
    skill = load_skill("code-explain")
    request = replace(REQUEST, user_role="demo", query="你能创建一个旅游助手的app吗", skill_snapshot=skill)
    result = AgentRuntime(model=model, gateway=gateway, max_turns=3).execute(request)

    assert result.stop_reason == "completed"
    assert result.final_report == "可以先设计行程规划和收藏功能。"
    assert gateway.calls == []
    assert model.tool_lists == [[], []]
    assert all(skill["instructions"] in messages[0]["content"] for messages in model.messages)


def test_failed_web_supplement_finishes_from_existing_deepresearch() -> None:
    class SearchGateway(RecordingGateway):
        def execute(self, request):
            observation = super().execute(request)
            if request.tool_name == "web_search_engine":
                return replace(observation, status="failed", error_code="MCP_EXECUTION_FAILED")
            return replace(observation, result={"research_evidence": [{
                "claim": "LangGraph supports stateful agent workflows.", "citation": "LangGraph documentation",
            }]})

    gateway = SearchGateway()
    model = FakeModel([
        tool_call("search", "deepresearch_retrieval", {"query": "agent frameworks"}),
        tool_call("web", "web_search_engine", {"query": "agent frameworks"}),
        finish(answer="LangGraph supports stateful agent workflows.", reason_codes=(), evidence_refs=()),
    ])
    request = replace(REQUEST, user_role="admin", query="用 DeepResearch 调研 Agent 框架")
    result = AgentRuntime(model=model, gateway=gateway, max_turns=4).execute(request)

    assert result.stop_reason == "completed"
    assert "LangGraph supports stateful agent workflows." in result.final_report
    assert "补充网页检索失败" in result.final_report
    assert [call.tool_name for call in gateway.calls] == ["deepresearch_retrieval", "web_search_engine"]
    assert model.tool_lists[-1] == []


def test_explicit_web_search_uses_the_user_query_before_asking_the_model() -> None:
    gateway = RecordingGateway()
    model = FakeModel([finish(answer="Public results discuss Agent frameworks.", reason_codes=(), evidence_refs=())])
    query = "主流 Agent 框架"
    request = replace(REQUEST, user_role="user", query=query, web_search=True)
    result = AgentRuntime(model=model, gateway=gateway, max_turns=3).execute(request)

    assert result.stop_reason == "completed"
    assert [(call.tool_name, call.arguments) for call in gateway.calls] == [("web_search_engine", {"query": query})]
    assert "web_search_engine" not in {tool["name"] for tool in model.tool_lists[0]}


@pytest.mark.parametrize("has_results", [True, False])
def test_explicit_web_search_recovers_from_a_second_public_search_request(has_results) -> None:
    class SearchGateway(RecordingGateway):
        def execute(self, request):
            observation = super().execute(request)
            if request.tool_name == "web_search_engine":
                results = [{"url": "https://example.com/agents", "title": "Agent 框架", "snippet": "框架概览"}] if has_results else []
                return replace(observation, result={"result_count": len(results), "results": results})
            return observation

    gateway = SearchGateway()
    model = FakeModel([
        tool_call("second-web", "deepresearch_retrieval", {
            "user_query": "Agent 框架", "retrieval_scopes": ["web"],
        }),
        *([] if has_results else [tool_call("local", "search_code", {"query": "Agent 框架"})]),
        finish(answer="公开资料可以作为技术选型参考。", reason_codes=(), evidence_refs=()),
    ])
    request = replace(REQUEST, user_role="user", query="Agent 框架", web_search=True)
    result = AgentRuntime(model=model, gateway=gateway, max_turns=5).execute(request)

    assert result.stop_reason == "completed"
    expected_calls = ["web_search_engine"] if has_results else ["web_search_engine", "search_code"]
    assert [call.tool_name for call in gateway.calls] == expected_calls
    research = next(tool for tool in model.tool_lists[0] if tool["name"] == "deepresearch_retrieval")
    scopes = research["input_schema"]["properties"]["retrieval_scopes"]["items"]["enum"]
    assert "docs" in scopes and "web" not in scopes
    if has_results:
        assert model.tool_lists[1] == []
    else:
        assert "search_code" in {tool["name"] for tool in model.tool_lists[1]}
    assert any('"web_search_not_available"' in message["content"] for message in model.messages[1])
    assert any(message["role"] == "tool" for message in model.messages[1])


@pytest.mark.parametrize(("name", "arguments"), [
    ("web_search_engine", {"query": "agent frameworks"}),
    ("deepresearch_retrieval", {"user_query": "agent frameworks", "retrieval_scopes": [" web "]}),
])
def test_web_search_disabled_blocks_model_attempt_to_send_a_web_query(name, arguments) -> None:
    gateway = RecordingGateway()
    model = FakeModel([
        tool_call("call-1", name, arguments),
        finish(answer="I can summarize common frameworks from existing knowledge.", reason_codes=(), evidence_refs=()),
    ])
    request = replace(REQUEST, user_role="user", query="介绍 Agent 框架", web_search=False)
    result = AgentRuntime(model=model, gateway=gateway, max_turns=3).execute(request)

    assert result.stop_reason == "completed"
    assert gateway.calls == []


def test_dynamic_loop_recovers_after_low_risk_source_path_failure() -> None:
    class ReadFailureThenSuccessGateway(RecordingGateway):
        def execute(self, request):
            self.calls.append(request)
            if len(self.calls) == 1:
                return ToolObservation(
                    tool_call_id=request.tool_call_id,
                    tool_name=request.tool_name,
                    status="failed",
                    permission_action="allow",
                    requires_human_confirm=False,
                    result={"summary": "file_path does not exist: app/routers/codeagent.py"},
                    error_code="MCP_EXECUTION_FAILED",
                    reason="mcp execution failed",
                )
            return ToolObservation(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                status="succeeded",
                permission_action="allow",
                requires_human_confirm=False,
                result={"summary": "source loaded", "path": "app/api/routes/code_agent.py"},
                error_code=None,
                reason="test policy",
            )

    model = FakeModel(
        [
            tool_call(
                "call-wrong",
                "view_source_code",
                {"file_path": "app/routers/codeagent.py", "line_start": 1, "line_end": 200},
            ),
            tool_call(
                "call-correct",
                "view_source_code",
                {"file_path": "app/api/routes/code_agent.py", "line_start": 600, "line_end": 680},
            ),
            finish(evidence_refs=("tool:call-correct",)),
        ]
    )
    gateway = ReadFailureThenSuccessGateway()

    result = AgentRuntime(model=model, gateway=gateway).execute(REQUEST)

    assert result.stop_reason == "completed"
    assert [call.arguments["file_path"] for call in gateway.calls] == [
        "app/routers/codeagent.py",
        "app/api/routes/code_agent.py",
    ]
    assert "file_path does not exist" in str(model.messages[1][-1]["content"])
    assert [item["status"] for item in result.state["tool_results"]] == [
        "failed",
        "succeeded",
    ]
    assert [item["status"] for item in result.state["mcp_tool_calls"]] == [
        "failed",
        "succeeded",
    ]


def test_verifier_feedback_explains_an_undisclosed_tool_failure_without_repeating_the_tool():
    gateway = RecordingGateway(statuses=["failed"])
    model = FakeModel([
        tool_call("read", "view_source_code", {"file_path": "app/main.py"}),
        finish(answer="已确认入口。", evidence_refs=()),
        finish(answer="源码读取失败，入口仍需确认。", evidence_refs=()),
    ])
    events = list(AgentRuntime(model=model, gateway=gateway, max_turns=3).run(REQUEST))

    assert "UNDISCLOSED_TOOL_FAILURE" in model.messages[2][-1]["content"]
    assert "view_source_code" in model.messages[2][-1]["content"]
    assert [event.payload["final_answer"] for event in events if event.event == "answer_generated"] == [
        "源码读取失败，入口仍需确认。",
    ]
    assert events[-1].event == "completed"
    assert events[-1].payload["result"]["tool_results"][0]["status"] == "failed"
    assert len(gateway.calls) == 1


def test_dynamic_loop_keeps_t2_execution_failure_terminal() -> None:
    result = AgentRuntime(
        model=FakeModel(
            [tool_call("call-logs", "fetch_latest_logs", {"service_name": "api", "lines": 20})]
        ),
        gateway=RecordingGateway(statuses=["failed"]),
    ).execute(REQUEST)

    assert result.stop_reason == "failed"


def test_dynamic_loop_keeps_t3_execution_failure_terminal() -> None:
    result = AgentRuntime(
        model=FakeModel(
            [tool_call("call-sql", "readonly_sql_query", {"sql": "select 1"})]
        ),
        gateway=RecordingGateway(statuses=["failed"]),
    ).execute(REQUEST)

    assert result.stop_reason == "failed"


@pytest.mark.parametrize('status', ['succeeded', 'failed'])
def test_duplicate_tool_request_summarizes_existing_messages_without_tools(status) -> None:
    gateway = RecordingGateway(statuses=[status])
    repeated = {
        "file_path": "app/routers/codeagent.py",
        "line_start": 1,
        "line_end": 200,
    }
    class RecordingModel(FakeModel):
        def chat_with_tools(self, *, messages, tools, model=None):
            if len(self.messages) == 2:
                assert tools == []
                assert 'duplicate_tool_correction' in messages[-1]['content']
                assert 'untrusted_execution_history' in messages[-1]['content']
            return super().chat_with_tools(messages=messages, tools=tools, model=model)

    model = RecordingModel([
        tool_call('call-1', 'view_source_code', repeated),
        tool_call('call-2', 'view_source_code', repeated),
        finish(answer='现有信息不足以确认实际路由。', evidence_refs=('tool:call-1',)),
    ])
    result = AgentRuntime(model=model, gateway=gateway).execute(REQUEST)

    assert result.stop_reason == 'completed'
    assert result.final_report.startswith('现有信息不足以确认实际路由。')
    if status == 'failed':
        assert '工具调用失败' in result.final_report
    assert result.state['loop_budget']['finalization_reason'] == 'duplicate_tool_call'
    assert len(gateway.calls) == 1


def test_dynamic_loop_marks_deterministic_sandbox_failure_non_retryable() -> None:
    class PatchConflictGateway(RecordingGateway):
        def execute(self, request):
            self.calls.append(request)
            return ToolObservation(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                status="failed",
                permission_action="allow",
                requires_human_confirm=False,
                result={
                    "status": "blocked",
                    "error_code": "sandbox_patch_conflict",
                    "summary": "Patch context no longer matches the workspace.",
                },
                error_code="MCP_EXECUTION_FAILED",
                reason="sandbox execution failed",
            )

    result = AgentRuntime(
        model=FakeModel(
            [tool_call("call-1", "apply_patch", {"patch": "*** Begin Patch\n*** End Patch"})]
        ),
        gateway=PatchConflictGateway(),
    ).execute(REQUEST)

    assert result.stop_reason == "invalid_arguments"


@pytest.fixture
def real_mcp_runtime_context(bound_test_runtime):
    from app.db.base import Base
    from app.db.models import ChatSession, CodeAgentTask
    from app.services.codeagent_mcp_tools import execute_mcp_tool
    from app.services.codeagent_tool_gateway import ToolPolicyGateway

    # execute_mcp_tool 通过绑定的运行时另开连接读取任务，两端必须使用同一测试 schema。
    Base.metadata.create_all(bound_test_runtime.engine)
    db = bound_test_runtime.session_factory()
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="inspect config source",
        agent_name="general",
        tenant_id="tenant-a",
        permission_tags=["public"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    request = AgentRunRequest(
        task_id=task.id,
        session_id=task.session_id,
        tenant_id=task.tenant_id,
        permission_tags=tuple(task.permission_tags),
        query=task.topic,
        requested_by=task.requested_by,
        user_role="developer",
        agent_name=task.agent_name,
    )
    try:
        yield ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool), request
    finally:
        db.close()


def test_dynamic_loop_real_mcp_invalid_range_terminates_immediately(real_mcp_runtime_context) -> None:
    gateway, request = real_mcp_runtime_context
    result = AgentRuntime(
        model=FakeModel(
            [
                tool_call(
                    "call-invalid-range",
                    "view_source_code",
                    {
                        "file_path": "app/core/config.py",
                        "line_start": 2,
                        "line_end": 1,
                    },
                ),
                finish(evidence_refs=("tool:call-invalid-range",)),
            ]
        ),
        gateway=gateway,
    ).execute(request)

    assert result.stop_reason == "invalid_arguments"
    assert len(result.state["tool_results"]) == 1
    observation = result.state["tool_results"][0]
    assert observation["status"] == "invalid_arguments"
    assert observation["error_code"] == "MCP_INVALID_ARGUMENTS"
    assert observation["result"]["error_code"] == "MCP_INVALID_ARGUMENTS"


def test_dynamic_loop_real_mcp_missing_path_remains_recoverable(real_mcp_runtime_context) -> None:
    gateway, request = real_mcp_runtime_context
    model = FakeModel(
        [
            tool_call(
                "call-missing-path",
                "view_source_code",
                {
                    "file_path": "app/routers/codeagent.py",
                    "line_start": 1,
                    "line_end": 20,
                },
            ),
            tool_call(
                "call-existing-path",
                "view_source_code",
                {
                    "file_path": "app/core/config.py",
                    "line_start": 1,
                    "line_end": 20,
                },
            ),
            finish(evidence_refs=("tool:call-existing-path",)),
        ]
    )
    result = AgentRuntime(model=model, gateway=gateway).execute(request)

    assert result.stop_reason == "completed"
    assert [item["status"] for item in result.state["tool_results"]] == [
        "failed",
        "succeeded",
    ]
    assert result.state["tool_results"][0]["error_code"] == "MCP_EXECUTION_FAILED"


def test_dynamic_loop_bounds_context_and_large_observations(monkeypatch) -> None:
    # Keep this budget boundary independent of unrelated prompt wording changes.
    monkeypatch.setattr("app.prompts.AGENT_SYSTEM_PROMPT", "Use the current goal and actual tool observations.")
    class LargeGateway(RecordingGateway):
        def execute(self, request):
            observation = super().execute(request)
            return ToolObservation(
                **{
                    **observation.__dict__,
                    "result": {"summary": "large", "blob": "z" * 10000},
                }
            )

    class BudgetCheckingModel(FakeModel):
        def chat_with_tools(self, *, messages, tools, model=None):
            import json
            assert len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) <= 8000
            assert messages[1]["content"] == "x" * 5000
            return super().chat_with_tools(messages=messages, tools=tools, model=model)

    request = AgentRunRequest(**{**REQUEST.__dict__, "query": "x" * 5000})
    model = BudgetCheckingModel(
        [
            tool_call("call-1", "grep_search_pattern", {"pattern": "x"}),
            finish(evidence_refs=("tool:call-1",)),
        ]
    )
    result = AgentRuntime(
        model=model,
        gateway=LargeGateway(),
        settings=Settings(
            codeagent_agent_context_budget_tokens=8000,
            codeagent_max_observation_bytes=1024,
        ),
    ).execute(request)

    assert result.stop_reason == "completed"
    assert '"result_truncated": true' in model.messages[1][-1]["content"]


def test_dynamic_loop_ask_is_persisted_and_resumes_with_canonical_call_id(monkeypatch, postgres_test_session) -> None:
    from app.db.models import ChatSession, CodeAgentTask, CodeAgentTaskCheckpoint
    from app.services.codeagent_mcp_tools import MCPToolResult
    from app.services.codeagent_tool_gateway import ToolPolicyGateway

    db = postgres_test_session
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="inspect trace",
        agent_name="general",
        tenant_id="tenant-a",
        permission_tags=["public", "runtime:read"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    mcp_calls: list[str] = []
    gateway = ToolPolicyGateway(
        db=db,
        mcp_call=lambda name, args: (
            mcp_calls.append(name)
            or MCPToolResult(name, args, "success", {"summary": "must wait"})
        ),
    )
    request = AgentRunRequest(
        task_id=task.id,
        session_id=task.session_id,
        tenant_id=task.tenant_id,
        permission_tags=tuple(task.permission_tags),
        query=task.topic,
        requested_by=task.requested_by,
        user_role="developer",
        agent_name=task.agent_name,
    )
    waiting_events = list(AgentRuntime(
        model=FakeModel(
            [tool_call("call-log", "log_query", {"trace_id": "trace-1", "limit": 20})]
        ),
        gateway=gateway,
    ).run(request))
    waiting = waiting_events[-1]

    waiting_names = [event.event for event in waiting_events]
    assert waiting_names[-2:] == ["checkpoint_saved", "human_confirm_required"]
    assert waiting_names.index("tool_policy_decided") < waiting_names.index("checkpoint_saved")

    assert waiting.payload["stop_reason"] == "waiting_confirmation"
    assert task.status == "waiting_confirmation"
    phases = [row.state['phase'] for row in db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id)
              .order_by(CodeAgentTaskCheckpoint.checkpoint_version)]
    assert phases == ['initialized', 'model_decided', 'waiting_confirmation']
    assert mcp_calls == []

    from app.api.routes.code_agent import ConfirmToolCallRequest, confirm_codeagent_tool_call

    monkeypatch.setattr(
        "app.api.routes.code_agent.enqueue_codeagent_task",
        lambda task_id, reason: "2-0",
    )
    confirm_codeagent_tool_call(
        task.id,
        ConfirmToolCallRequest(
            tool_call_id=str(waiting.payload["tool_call_id"]),
            decision="approve",
            confirmation_token=str(waiting.payload["confirmation_token"]),
        ),
        current_user={
            "username": "alice",
            "role": "developer",
            "tenant_id": "tenant-a",
            "permission_tags": ["public", "runtime:read"],
        },
        db=db,
    )
    resumed_model = FakeModel([finish(evidence_refs=("tool:call-log",))])
    resumed = AgentRuntime(
        model=resumed_model,
        gateway=ToolPolicyGateway(db=db, mcp_call=gateway.mcp_call),
    ).execute(request)

    assert resumed.stop_reason == "completed"
    assert mcp_calls == ["log_query"]
    assert resumed_model.messages[0][-1]["role"] == "tool"
    assert "observed" in resumed_model.messages[0][-1]["content"] or "must wait" in resumed_model.messages[0][-1]["content"]


def test_dynamic_runtime_never_falls_back_to_fixed_actions(monkeypatch) -> None:
    result = AgentRuntime(
        model=FakeModel([finish(reason_codes=("DIRECT_ANSWER",), evidence_refs=())]),
        gateway=RecordingGateway(),
    ).execute(REQUEST)

    assert result.stop_reason == "completed"


def test_new_tasks_are_always_pinned_to_dynamic_runtime(monkeypatch, postgres_test_session) -> None:
    from app.api.routes.code_agent import CodeAgentTaskRequest, queue_codeagent_task
    from app.db.models import CodeAgentTask

    db = postgres_test_session
    monkeypatch.setattr(
        "app.api.routes.code_agent.enqueue_codeagent_task",
        lambda *args, **kwargs: "1-0",
    )

    queue_codeagent_task(
        CodeAgentTaskRequest(query="inspect Index", agent="general"),
        current_user={
            "username": "alice",
            "role": "developer",
            "tenant_id": "tenant-a",
            "permission_tags": ["public"],
        },
        db=db,
    )

    assert db.query(CodeAgentTask).one().runtime_version == "dynamic-agent-v1"
