from dataclasses import replace
import json

import pytest

from app.db.models import CodeAgentTask, CodeAgentTaskCheckpoint, CodeAgentToolCall
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_context import assemble_context
from app.services.codeagent_context_builder import ContextBuilder, estimate_message_tokens
from app.services.codeagent_semantic_judge import InProcessSemanticJudge, SemanticJudgeResult
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.codeagent_tool_call_store import transition_tool_call
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_verifier import verify_completion
from test_codeagent_durable_execution import durable_task, interrupt_at, SourceProvider
from test_codeagent_dynamic_loop import REQUEST, FakeModel, RecordingGateway, finish, tool_call
from test_codeagent_side_effects import EffectProvider, adapter


pytestmark = pytest.mark.usefixtures("bound_test_runtime")

FOLLOW_UP = "我希望用Python生成，用于ai行为监控"
CODE_REQUEST = "请给出用于 AI 行为监控的 Python 代码。"
OFF_TOPIC = "Agent Harness 是用于测试和部署 AI Agent 的运行环境。"
CODE_ANSWER = "下面是记录 AI 行为事件的示例，尚未运行。\n```python\nimport json\ndef record(event):\n    print(json.dumps(event, ensure_ascii=False))\n```"
HISTORY = [{"question": "如何设计 Agent Harness？", "answer": "可以记录 AI 的工具调用事件。"}]


class RubricModel:
    def __init__(self, **overrides):
        self.output = dict(accepted=True, reason_codes=[], groundedness=1.0,
            contradiction=0.0, disclosure=1.0, goal_alignment=0.95, task_completion=0.95)
        self.output.update(overrides)

    def evaluate_rubric(self, **kwargs):
        return self.output


@pytest.mark.parametrize(("dimension", "reason"), [
    ("goal_alignment", "USER_GOAL_NOT_SATISFIED"),
    ("task_completion", "TASK_REQUIREMENTS_MISSING"),
])
def test_low_goal_scores_reject_even_when_local_model_claims_acceptance(dimension, reason):
    context = assemble_context({"user_query": FOLLOW_UP, "conversation_history": HISTORY}, 4000)
    result = verify_completion(context, OFF_TOPIC,
        semantic_judge=InProcessSemanticJudge(RubricModel(**{dimension: 0.1})))
    assert not result.accepted
    assert reason in result.reason_codes
    assert result.semantic_scores[dimension] == 0.1
    assert result.required_next_actions == ()
    assert result.semantic_status == "rejected"


@pytest.mark.parametrize("query", [CODE_REQUEST, "Please generate Python code to monitor AI actions.",
    "请写 Python code，记录 agent actions。", "请提供Python代码，记录工具调用。"])
def test_explicit_code_request_cannot_finish_with_definition_or_claimed_completion(query):
    context = assemble_context({"user_query": query}, 4000)
    result = verify_completion(context, "Python code 用于监控。任务已经完成。" + OFF_TOPIC)
    assert not result.accepted
    assert "TASK_REQUIREMENTS_MISSING" in result.reason_codes


@pytest.mark.parametrize(("query", "answer"), [
    (CODE_REQUEST, CODE_ANSWER),
    (CODE_REQUEST, "你希望监控工具调用，还是模型输出？请确认事件输入格式。"),
    (CODE_REQUEST, "Could you provide the event schema before I write the monitor?"),
    (CODE_REQUEST, "What fields should each monitoring event contain?"),
    (CODE_REQUEST, "事件需要哪些字段？"),
    (CODE_REQUEST, "无法访问你的运行环境；请提供事件格式后，我可以给出适配代码。"),
    (CODE_REQUEST, "I cannot access the private event stream. Please provide a sample event."),
    ("解释 Agent Harness 的作用", OFF_TOPIC),
    ("Explain Python code monitoring; do not write code.", OFF_TOPIC),
    ("Explain how to generate Python code for monitoring.", OFF_TOPIC),
    ("解释如何编写 Python 监控代码。", OFF_TOPIC),
    ("请提供 Python 代码生成的原理说明。", OFF_TOPIC),
    ("解释 Python 监控原理，不需要生成代码。", OFF_TOPIC),
    (FOLLOW_UP, "需要先确认监控对象：你希望记录工具调用还是模型输出？"),
])
def test_structural_guard_preserves_code_clarification_limitations_and_explanations(query, answer):
    result = verify_completion(assemble_context({"user_query": query}, 4000), answer)
    assert result.accepted
    assert result.semantic_status == "degraded"
    assert "semantic_judge_unavailable" in result.notes


def test_unavailable_semantic_judge_has_no_acceptance_verdict():
    context = assemble_context({"user_query": "Explain a harness"}, 1000)
    assessment = InProcessSemanticJudge().evaluate(context, OFF_TOPIC)
    assert not assessment.available
    assert assessment.accepted is None
    result = verify_completion(context, OFF_TOPIC)
    assert result.accepted
    assert result.semantic_status == "degraded"
    assert result.semantic_scores == {}


@pytest.mark.parametrize("score", [None, "invalid", float("nan"), float("inf"), -0.1, 1.1, True])
def test_invalid_semantic_scores_are_bounded_rejections(score):
    result = verify_completion(assemble_context({"user_query": "Explain"}, 1000), OFF_TOPIC,
        semantic_judge=InProcessSemanticJudge(RubricModel(goal_alignment=score)))
    assert not result.accepted
    assert "SEMANTIC_JUDGE_INVALID_OUTPUT" in result.reason_codes


def test_judge_failure_and_legacy_rubric_are_explicitly_degraded():
    class BrokenModel:
        def evaluate_rubric(self, **kwargs):
            raise RuntimeError("private model failure")

    class LegacyJudge:
        def evaluate(self, context, answer):
            return SemanticJudgeResult(True, True, (), {"groundedness": 1.0})

    context = assemble_context({"user_query": "Explain"}, 1000)
    for judge in (InProcessSemanticJudge(BrokenModel()), LegacyJudge()):
        result = verify_completion(context, OFF_TOPIC, semantic_judge=judge)
        assert result.accepted
        assert result.semantic_status == "degraded"
        assert "private model failure" not in str(result)
    broken = verify_completion(context, OFF_TOPIC, semantic_judge=InProcessSemanticJudge(BrokenModel()))
    assert "semantic_judge_error" in broken.notes


def test_generic_design_limitation_cannot_replace_requested_source():
    answer = "监控程序不能阻塞主线程。建议使用队列解耦事件采集和处理。"
    result = verify_completion(assemble_context({"user_query": CODE_REQUEST}, 2000), answer)
    assert not result.accepted
    assert "TASK_REQUIREMENTS_MISSING" in result.reason_codes


def test_complete_semantic_assessment_can_accept_a_natural_clarification():
    result = verify_completion(assemble_context({"user_query": CODE_REQUEST}, 2000),
        "What event payload will the existing application emit?",
        semantic_judge=InProcessSemanticJudge(RubricModel()))
    assert result.accepted
    assert result.semantic_status == "passed"


def test_structural_guard_preserves_existing_semantic_rejection_reasons():
    class LegacyRejectJudge:
        def evaluate(self, context, answer):
            return SemanticJudgeResult(True, False, ("LOCAL_GROUNDING_REJECTED",), {"groundedness": 0.0})

    result = verify_completion(assemble_context({"user_query": CODE_REQUEST}, 2000), OFF_TOPIC,
        semantic_judge=LegacyRejectJudge())
    assert not result.accepted
    assert set(result.reason_codes) == {"LOCAL_GROUNDING_REJECTED", "TASK_REQUIREMENTS_MISSING"}
    assert result.semantic_status == "rejected"


def test_history_compaction_is_disclosed_to_semantic_assessment():
    history = [{"question": "background " + "x" * 4000 + " monitor tool duration " + "y" * 4000,
        "answer": "Use an event listener."}]
    context = assemble_context({"user_query": "Generate it in Python.", "conversation_history": history}, 1500)
    assert context.conversation_history_compacted
    assert context.compacted
    result = verify_completion(context, CODE_ANSWER,
        semantic_judge=InProcessSemanticJudge(RubricModel()))
    assert result.accepted
    assert result.semantic_status == "degraded"
    assert "semantic_conversation_history_compacted" in result.notes


def test_verifier_context_retains_current_constraints_and_history_under_compaction():
    query = "背景信息。" * 1400 + "\n本轮必须使用 Python，并用于 AI 行为监控。"
    context = assemble_context({"user_query": query, "conversation_history": HISTORY,
        "dynamic_observations": [{"result": {"summary": "details" * 1000}}] * 20}, 5000)
    assert context.user_goal == query
    assert context.conversation_history == tuple(HISTORY)
    assert not context.goal_truncated
    assert context.estimated_tokens <= 5000
    tiny = assemble_context({"user_query": query, "conversation_history": HISTORY}, 128)
    assert tiny.goal_truncated
    assert tiny.estimated_tokens <= 128


def test_inference_history_compaction_preserves_authoritative_current_request():
    messages = [{"role": "system", "content": "Use the current request."},
        {"role": "user", "content": FOLLOW_UP}]
    history = [{"question": "Old question " + "x" * 3000,
        "answer": "Agent Harness " + "y" * 3000}] * 10
    projected = ContextBuilder(budget_tokens=2200).build_context({
        "task": FOLLOW_UP, "messages": messages, "conversation_history": history})
    assert projected[1]["content"] == FOLLOW_UP
    assert estimate_message_tokens(projected) <= 2200
    assert any("untrusted_conversation_history" in item["content"] for item in projected)


def test_runtime_repairs_rejected_answer_with_finish_only_and_no_tool_replay():
    class RecordingModel(FakeModel):
        def __init__(self, responses):
            super().__init__(responses)
            self.tool_sets = []

        def chat_with_tools(self, **kwargs):
            self.tool_sets.append(kwargs["tools"])
            return super().chat_with_tools(**kwargs)

    gateway = RecordingGateway()
    model = RecordingModel([tool_call("effect", "create_ticket", {"title": "monitor"}),
        finish(answer=OFF_TOPIC, evidence_refs=()), finish(answer=CODE_ANSWER, evidence_refs=())])
    result = AgentRuntime(gateway=gateway, model=model, max_turns=4).execute(
        replace(REQUEST, query=CODE_REQUEST))
    assert result.stop_reason == "completed"
    assert result.final_report == CODE_ANSWER
    assert len(gateway.calls) == 1
    assert model.tool_sets[-1] == []
    rejected = result.state["decision_trace"][-2]
    assert rejected["verification"]["reason_codes"] == ("TASK_REQUIREMENTS_MISSING",)
    history = json.loads(model.messages[-1][-1]["content"])["untrusted_execution_history"]
    feedback = json.loads(history[-1]["content"])
    assert feedback["verification_failed"]["reason_codes"] == ["TASK_REQUIREMENTS_MISSING"]


def test_repeated_goal_rejections_consume_only_one_correction():
    model = FakeModel([finish(answer=OFF_TOPIC, evidence_refs=())] * 3)
    result = AgentRuntime(gateway=RecordingGateway(), model=model, max_turns=3).execute(
        replace(REQUEST, query=CODE_REQUEST))
    assert result.status == "failed"
    assert result.stop_reason == "verifier_correction_exhausted"
    assert len(model.messages) == 2
    assert not result.state["verification"]["accepted"]
    assert OFF_TOPIC not in result.final_report


def test_terminal_goal_rejection_survives_interruption_without_another_judgment(durable_task):
    db, task, request = durable_task
    task.topic = CODE_REQUEST
    db.commit()
    request = replace(request, query=CODE_REQUEST)
    gateway = ToolPolicyGateway(db=db)
    interrupt_at(AgentRuntime(gateway=gateway,
        model=FakeModel([finish(answer=OFF_TOPIC, evidence_refs=())]), max_turns=1),
        request, "verification_failed")
    saved = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
        CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    assert saved.state["dynamic_decisions"][-1]["verification"]["reason_codes"] == ["TASK_REQUIREMENTS_MISSING"]
    model = FakeModel([])
    result = AgentRuntime(gateway=gateway, model=model, max_turns=10).execute(request)
    assert result.stop_reason == "verification_failed"
    assert tuple(result.state["verification"]["reason_codes"]) == ("TASK_REQUIREMENTS_MISSING",)
    assert not model.messages


@pytest.mark.parametrize("attempt_tool_replay", [False, True])
def test_approved_side_effect_is_not_repeated_after_goal_feedback_and_resume(durable_task, attempt_tool_replay):
    db, task, request = durable_task
    task.permission_tags = ["public", "workspace:read", "workspace:write", "workspace:execute"]
    db.commit()
    request = replace(request, permission_tags=tuple(task.permission_tags))
    provider = EffectProvider()

    def tools(name, arguments):
        if name == "apply_patch":
            return provider(name, arguments)
        return MCPToolResult(name, arguments, "success", {"summary": "Verified", "exit_code": 0})

    class GoalJudge:
        def evaluate(self, context, answer):
            return InProcessSemanticJudge(RubricModel(
                goal_alignment=0.0 if answer == OFF_TOPIC else 1.0)).evaluate(context, answer)

    gateway = ToolPolicyGateway(db=db, mcp_call=tools,
        side_effect_adapters={"apply_patch": adapter(provider)})
    patch = tool_call("patch", "apply_patch", {
        "file_path": "/mnt/user-data/app.py", "old_text": "old", "new_text": "new"})
    first = AgentRuntime(gateway=gateway, model=FakeModel([patch]), max_turns=8).execute(request)
    assert first.stop_reason == "waiting_confirmation"

    def approve(name, claim):
        call = db.query(CodeAgentToolCall).filter_by(task_id=task.id, tool_name=name).one()
        transition_tool_call(db, tenant_id=task.tenant_id, task_id=task.id, tool_call_id=call.tool_call_id,
            expected_status="waiting_confirmation", next_status="approved")
        task.status, task.execution_claim_id = "running", claim
        db.commit()
        return replace(request, execution_claim_id=claim)

    request = approve("apply_patch", "approved-patch")
    second = AgentRuntime(gateway=gateway, model=FakeModel([
        tool_call("diff", "git_diff", {}),
        tool_call("test", "run_test", {"test_target": "tests/test_app.py"})]), max_turns=8).execute(request)
    assert second.stop_reason == "waiting_confirmation"
    request = approve("run_test", "approved-test")
    interrupt_at(AgentRuntime(gateway=gateway, semantic_judge=GoalJudge(),
        model=FakeModel([finish(answer=OFF_TOPIC, evidence_refs=())]), max_turns=8),
        request, "verification_failed")
    response = patch if attempt_tool_replay else finish(answer=CODE_ANSWER, evidence_refs=())
    result = AgentRuntime(gateway=gateway, semantic_judge=GoalJudge(),
        model=FakeModel([response]), max_turns=8).execute(request)
    assert result.stop_reason == ("verifier_correction_exhausted" if attempt_tool_replay else "completed")
    assert provider.effects == 1
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id, tool_name="apply_patch").count() == 1


def test_offline_follow_up_bad_case_restores_history_and_repairs_after_checkpoint(durable_task):
    db, task, request = durable_task
    parent = CodeAgentTask(session_id=task.session_id, requested_by="alice", tenant_id="tenant-a",
        permission_tags=["public"], topic=HISTORY[0]["question"], status="completed",
        final_report=HISTORY[0]["answer"])
    db.add(parent)
    db.flush()
    task.parent_task_id = parent.id
    task.topic = FOLLOW_UP
    db.commit()
    request = replace(request, query=FOLLOW_UP)

    class FixtureJudge:
        def evaluate(self, context, answer):
            assert context.user_goal == FOLLOW_UP
            assert context.conversation_history == tuple(HISTORY)
            accepted = answer == CODE_ANSWER
            return SemanticJudgeResult(True, accepted,
                () if accepted else ("USER_GOAL_NOT_SATISFIED",),
                {"goal_alignment": 1.0 if accepted else 0.0, "task_completion": 1.0 if accepted else 0.0})

    first = FakeModel([finish(answer=OFF_TOPIC, evidence_refs=())])
    gateway = ToolPolicyGateway(db=db, mcp_call=SourceProvider())
    interrupt_at(AgentRuntime(gateway=gateway, model=first, semantic_judge=FixtureJudge(),
        max_turns=3, context_builder=ContextBuilder(budget_tokens=10000)), request, "verification_failed")
    saved = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
        CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    assert saved.state["phase"] == "verification_feedback"
    assert set(saved.state["dynamic_decisions"][-1]["verification"]["reason_codes"]) == {
        "USER_GOAL_NOT_SATISFIED", "TASK_REQUIREMENTS_MISSING"}
    assert saved.state["identity"]["query"] == FOLLOW_UP
    assert saved.state["conversation_history"] == HISTORY
    assert saved.state["conversation_history_compacted"] is False
    second = FakeModel([finish(answer=CODE_ANSWER, evidence_refs=())])
    result = AgentRuntime(gateway=gateway, model=second, semantic_judge=FixtureJudge(), max_turns=10,
        context_builder=ContextBuilder(budget_tokens=20000)).execute(request)
    assert result.stop_reason == "completed"
    assert result.final_report == CODE_ANSWER
    assert result.state["verification"]["semantic_status"] == "passed"
    assert second.messages[0][1]["content"] == FOLLOW_UP
    latest = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
        CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    assert latest.state["loop_policy"]["turns"]["hard_turns"] == 3
    assert latest.state["context_budget_tokens"] == 10000
    assert latest.state["conversation_history_compacted"] is False
    db.refresh(task)
    assert task.status == "completed"


def test_runtime_preserves_history_compaction_marker_after_resume(durable_task):
    db, task, request = durable_task
    # The topic fits the character limit but exceeds the context's UTF-8 byte budget.
    topic = "Background " + "甲" * 1900 + " required event fields " + "乙" * 1900
    parent = CodeAgentTask(session_id=task.session_id, requested_by="alice", tenant_id="tenant-a",
        permission_tags=["public"], topic=topic,
        status="completed", final_report="Track duration.")
    db.add(parent)
    db.flush()
    task.parent_task_id = parent.id
    db.commit()
    gateway = ToolPolicyGateway(db=db, mcp_call=SourceProvider())
    interrupt_at(AgentRuntime(gateway=gateway, model=FakeModel([
        tool_call("read", "search_code", {"query": "events"})]),
        context_builder=ContextBuilder(budget_tokens=10000)), request, "tool_call_completed")
    saved = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
        CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    assert saved.state["conversation_history_compacted"] is True
    result = AgentRuntime(gateway=gateway, model=FakeModel([finish(answer=CODE_ANSWER, evidence_refs=())]),
        semantic_judge=InProcessSemanticJudge(RubricModel()),
        context_builder=ContextBuilder(budget_tokens=20000)).execute(request)
    assert result.stop_reason == "completed"
    assert result.state["verification"]["semantic_status"] == "degraded"
    assert "semantic_conversation_history_compacted" in result.state["verification"]["notes"]
