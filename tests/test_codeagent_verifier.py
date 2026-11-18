from __future__ import annotations

import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

from app.services.codeagent_context import assemble_context
from app.services.codeagent_semantic_judge import InProcessSemanticJudge, SemanticJudgeResult
from app.services.codeagent_verifier import verify_completion


@pytest.mark.parametrize(('reference', 'accepted'), [
    ('https://example.invalid/failed-result', False),
    ('tool:failed-call', True),
])
def test_full_trace_keeps_failed_call_ids_but_rejects_failed_result_citations(reference, accepted):
    failed_observation = {
        'tool_call_id': 'failed-call',
        'tool_name': 'view_source_code',
        'status': 'failed',
        'result': {'url': 'https://example.invalid/failed-result'},
    }
    context = assemble_context({'user_query': 'Check the route'}, budget=1000)

    result = verify_completion(context, 'The lookup failed.', allow_partial=True,
                               tool_observations=[failed_observation], claimed_evidence_refs=[reference])

    assert result.accepted is accepted
    if not accepted:
        assert 'EVIDENCE_REF_NOT_OBSERVED' in result.reason_codes


def test_verifier_rejects_claimed_test_success_without_test_observation() -> None:
    context = assemble_context(
        {
            "user_query": "fix bug",
            "tenant_id": "tenant-a",
            "permission_tags": ["public"],
            "dynamic_observations": [
                {
                    "tool_call_id": "call-1",
                    "tool_name": "view_source_code",
                    "status": "succeeded",
                    "result": {"citation": "app/main.py:10"},
                }
            ],
        },
        budget=1000,
    )

    result = verify_completion(context, "修复已完成，所有测试已通过。")

    assert result.accepted is False
    assert "UNVERIFIED_TEST_CLAIM" in result.reason_codes
    assert "run_tests" in result.required_next_actions


def test_verifier_rejects_undisclosed_failure_conflict_and_ungrounded_root_cause() -> None:
    context = assemble_context(
        {
            "user_query": "find root cause",
            "tenant_id": "tenant-a",
            "permission_tags": ["public"],
            "dynamic_observations": [
                {
                    "tool_call_id": "call-1",
                    "tool_name": "grep_search_pattern",
                    "status": "failed",
                    "result": {"summary": "grep failed"},
                }
            ],
            "conflicts": [{"left": "A", "right": "B"}],
        },
        budget=1000,
    )

    result = verify_completion(context, "根因已经确认，是 Index 实现错误。")

    assert result.accepted is False
    assert {"UNGROUNDED_ROOT_CAUSE", "UNDISCLOSED_TOOL_FAILURE", "UNDISCLOSED_CONFLICT"}.issubset(
        result.reason_codes
    )


def test_verifier_rejects_external_web_claim_disguised_as_project_fact() -> None:
    context = assemble_context(
        {
            "user_query": "inspect project",
            "tenant_id": "tenant-a",
            "permission_tags": ["public"],
            "dynamic_observations": [
                {
                    "tool_call_id": "call-web",
                    "tool_name": "web_search_engine",
                    "status": "succeeded",
                    "result": {
                        "results": [{"url": "https://example.com", "title": "generic advice"}],
                        "citation": "https://example.com",
                    },
                }
            ],
        },
        budget=1000,
    )

    result = verify_completion(context, "项目代码已经确认使用这个修复方案。")

    assert result.accepted is False
    assert "EXTERNAL_SOURCE_AS_PROJECT_FACT" in result.reason_codes


def test_deterministic_failure_cannot_be_overridden_by_semantic_judge() -> None:
    class AlwaysAcceptJudge:
        def evaluate(self, context, answer):
            return SemanticJudgeResult(
                available=True,
                accepted=True,
                reason_codes=(),
                scores={"groundedness": 1.0},
            )

    context = assemble_context(
        {"user_query": "test", "tenant_id": "t", "permission_tags": ["public"]},
        budget=500,
    )

    result = verify_completion(context, "All tests passed.", semantic_judge=AlwaysAcceptJudge())

    assert result.accepted is False
    assert "UNVERIFIED_TEST_CLAIM" in result.reason_codes


def test_verifier_rejects_model_citation_without_matching_observation() -> None:
    context = assemble_context(
        {
            "user_query": "inspect source",
            "tenant_id": "t",
            "permission_tags": ["public"],
            "dynamic_decisions": [
                {"evidence_refs": ["app/missing.py:99"], "reason_codes": ["SOURCE_VERIFIED"]}
            ],
        },
        budget=500,
    )

    result = verify_completion(context, "根据 app/missing.py:99 已确认实现。")

    assert result.accepted is False
    assert "EVIDENCE_REF_NOT_OBSERVED" in result.reason_codes


def test_grounded_answer_passes_when_semantic_judge_is_unavailable() -> None:
    context = assemble_context(
        {
            "user_query": "inspect source",
            "tenant_id": "t",
            "permission_tags": ["public"],
            "dynamic_observations": [
                {
                    "tool_call_id": "call-1",
                    "tool_name": "view_source_code",
                    "status": "succeeded",
                    "result": {"citation": "app/main.py:10", "summary": "Index found"},
                }
            ],
        },
        budget=500,
    )

    result = verify_completion(context, "根据 app/main.py:10，Index 定义已找到。")

    assert result.accepted is True
    assert "semantic_judge_unavailable" in result.notes


def test_verifier_requires_rag_unavailable_disclosure() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "tool_call_id": "call-rag",
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "timeout",
                        "fallback_strategy": "local_keyword",
                    },
                }
            ],
        },
        budget=500,
    )

    result = verify_completion(context, "这里是本地检索结果。")

    assert result.accepted is False
    assert "RAG_DEGRADATION_NOT_DISCLOSED" in result.reason_codes
    assert "explicit RAG degradation disclosure" in result.missing_evidence
    assert "disclose_rag_degradation" in result.required_next_actions


def test_verifier_accepts_explicit_rag_unavailable_disclosure() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "tool_call_id": "call-rag",
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "timeout",
                        "fallback_strategy": "local_keyword",
                    },
                }
            ],
        },
        budget=500,
    )

    result = verify_completion(
        context,
        "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。",
    )

    assert result.accepted is True


def test_verifier_requires_exact_fail_closed_disclosure() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "tool_call_id": "call-rag",
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "internal timeout must not leak",
                        "fallback_strategy": "fail_closed",
                    },
                }
            ],
        },
        budget=500,
    )
    unavailable_prefix = (
        "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
    )
    fail_closed_prefix = (
        "[检索不可用] RAG 服务当前不可用，且已配置为不使用本地知识回退；本次回答可能缺少知识库依据。"
    )

    wrong = verify_completion(context, unavailable_prefix)
    correct = verify_completion(context, fail_closed_prefix)

    assert "RAG_DEGRADATION_NOT_DISCLOSED" in wrong.reason_codes
    assert correct.accepted is True
    assert "internal timeout must not leak" not in fail_closed_prefix


def test_verifier_mixed_outages_require_fail_closed_disclosure() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "rag_status": "degraded",
                        "fallback_strategy": "vector_only",
                    }
                },
                {
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "rag_status": "unavailable",
                        "fallback_strategy": "local_keyword",
                    }
                },
                {
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "rag_status": "bad_response",
                        "fallback_strategy": "fail_closed",
                    }
                },
            ],
        },
        budget=500,
    )
    fail_closed_prefix = (
        "[检索不可用] RAG 服务当前不可用，且已配置为不使用本地知识回退；本次回答可能缺少知识库依据。"
    )

    assert verify_completion(context, fail_closed_prefix).accepted is True


def test_verifier_requires_internal_degraded_disclosure() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "tool_call_id": "call-rag",
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "rag_status": "degraded",
                        "rag_degradation_reason": "rerank_failed",
                        "fallback_strategy": "vector_only",
                    },
                }
            ],
        },
        budget=500,
    )

    wrong = verify_completion(
        context,
        "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。",
    )
    correct = verify_completion(
        context,
        "[检索降级] RAG 服务可用，但向量检索或重排未完整执行，本次结果使用了降级召回。",
    )

    assert "RAG_DEGRADATION_NOT_DISCLOSED" in wrong.reason_codes
    assert correct.accepted is True


def test_in_process_semantic_judge_uses_fixed_rubric_and_zero_temperature() -> None:
    calls = []

    class LocalModel:
        def evaluate_rubric(self, **kwargs):
            calls.append(kwargs)
            return {
                "accepted": True,
                "reason_codes": [],
                "groundedness": 0.95,
                "contradiction": 0.0,
                "disclosure": 0.9,
                "goal_alignment": 0.95,
                "task_completion": 0.9,
            }

    context = assemble_context(
        {"user_query": "answer", "tenant_id": "t", "permission_tags": ["public"]},
        budget=500,
    )
    result = InProcessSemanticJudge(LocalModel()).evaluate(context, "grounded answer")

    assert result.accepted is True
    assert calls[0]["temperature"] == 0.0
    assert calls[0]["rubric_version"] == "codeagent.semantic.v2"


def test_runtime_continues_after_repairable_verification_failure() -> None:
    from app.services.codeagent_agent_runtime import AgentRunRequest, AgentRuntime
    from app.services.codeagent_tool_gateway import ToolObservation
    from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall

    def response(decision):
        return ModelAgentResponse(decision=decision, model="fake", raw={})

    class Model:
        def __init__(self):
            self.responses = [
                response(
                    AgentDecision(
                        action="finish",
                        reason_codes=("ROOT_CAUSE_IDENTIFIED",),
                        evidence_refs=(),
                        decision_summary="Root cause proposed without evidence.",
                        tool_call=None,
                        final_answer="Root cause is the Index implementation.",
                    )
                ),
                response(
                    AgentDecision(
                        action="call_tool",
                        reason_codes=("COLLECT_PROJECT_EVIDENCE",),
                        evidence_refs=(),
                        decision_summary="Inspect the source.",
                        tool_call=ModelToolCall(
                            id="call-1",
                            name="view_source_code",
                            arguments={
                                "file_path": "app/main.py",
                                "line_start": 1,
                                "line_end": 40,
                            },
                        ),
                        final_answer=None,
                    )
                ),
                response(
                    AgentDecision(
                        action="finish",
                        reason_codes=("ROOT_CAUSE_VERIFIED",),
                        evidence_refs=("tool:call-1", "app/main.py:10"),
                        decision_summary="Source evidence verifies the root cause.",
                        tool_call=None,
                        final_answer="Root cause is the Index implementation at app/main.py:10.",
                    )
                ),
            ]

        def chat_with_tools(self, *, messages, tools, model=None):
            return self.responses.pop(0)

    class Gateway:
        def __init__(self):
            self.calls = []

        def execute(self, request):
            self.calls.append(request)
            return ToolObservation(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                status="succeeded",
                permission_action="allow",
                requires_human_confirm=False,
                result={"summary": "Index implementation found", "citation": "app/main.py:10"},
                error_code=None,
                reason="allowed",
            )

    gateway = Gateway()
    result = AgentRuntime(model=Model(), gateway=gateway, max_turns=4).execute(
        AgentRunRequest(
            task_id="task-1",
            session_id="session-1",
            tenant_id="tenant-a",
            permission_tags=("public",),
            query="Find the root cause",
            requested_by="alice",
            user_role="developer",
            agent_name="general",
        )
    )

    assert result.stop_reason == "completed"
    assert len(gateway.calls) == 1
    assert result.state["verification"]["accepted"] is True
