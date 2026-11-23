from copy import deepcopy
from dataclasses import asdict, replace

import pytest

from app.core.config import Settings
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_completion_operations import requested_operations
from app.services.codeagent_context import assemble_context
from app.services.codeagent_tool_call_store import get_latest_task_checkpoint
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.codeagent_verifier import verify_completion
from app.services.model_errors import ModelProtocolError
from test_codeagent_durable_execution import durable_task, interrupt_at
from test_codeagent_dynamic_loop import FakeModel, RecordingGateway, REQUEST, finish, tool_call


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


def proposal(answer):
    return finish(answer=answer, reason_codes=(), evidence_refs=())


@pytest.mark.parametrize(("query", "answer"), [
    ("你会干什么？", "我可以写代码、解释报错。涉及实际执行时，不能凭空声称编译、运行或测试通过。"),
    ("你会干什么？", "我可以帮你检查代码是否满足所有测试通过这一条件。"),
    ("写一个冒泡排序", "下面是示例。\n```python\ndef sort(a):\n    for i in range(len(a)):\n"
                     "        for j in range(1, len(a)-i):\n            if a[j-1] > a[j]:\n"
                     "                a[j-1], a[j] = a[j], a[j-1]\n    return a\n```"),
    ("怎么运行测试？", "在项目目录运行 `pytest` 即可。"),
    ("讲解如何修改文件并运行测试。", "先编辑文件，然后在终端运行 `pytest`。"),
    ("不用再运行测试，给我讲讲原理。", "测试通过后再发布。"),
    ("运行测试前有什么准备工作？", "先安装项目依赖。"),
    ("Run tests before deployment: what does this mean?", "It describes a release check."),
])
def test_ordinary_finish_delivers_first_proposal_without_entering_verification(query, answer):
    model = FakeModel([proposal(answer)] * 3)
    events = list(AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=3)
                  .run(replace(REQUEST, query=query)))
    assert [e.event for e in events if e.stage == "verifier"] == []
    assert events[-1].payload["result"]["completion_outcome"] == "direct"
    assert events[-1].payload["result"]["final_report"] == answer
    assert len(model.messages) == 1


@pytest.mark.parametrize(("query", "expected_action"), [
    ("请在仓库里运行测试", "run_test"),
    ("Please run the build.", "run_build"),
    ("请修改仓库里的 app.py", "apply_patch"),
    ("请实际运行 pytest。", "run_test"),
    ("Run pytest in this repo.", "run_test"),
    ("请运行 npm test 并展示结果。", "run_test"),
])
def test_requested_operation_requires_evidence_even_when_answer_omits_claim(query, expected_action):
    model = FakeModel([proposal("好的。")] * 5)
    events = list(AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=5)
                  .run(replace(REQUEST, query=query)))
    rejected = [e.payload for e in events if e.event == "verification_failed"]
    assert [r["correction_scheduled"] for r in rejected] == [True, False]
    assert expected_action in rejected[0]["verification"]["required_next_actions"]
    assert events[-1].payload["result"]["completion_outcome"] == "blocked"
    assert events[-1].payload["stop_reason"] == "verifier_correction_exhausted"
    assert len(model.messages) == 2


def test_requested_test_can_be_collected_during_the_one_continuation():
    model = FakeModel([proposal("好的。"), tool_call("test", "run_test", {"test_target": "tests"}),
                       proposal("测试已通过。")])
    events = list(AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=6)
                  .run(replace(REQUEST, query="请实际运行测试。")))
    assert events[-1].payload["result"]["completion_outcome"] == "verified"
    assert events[-1].payload["result"]["final_report"] == "测试已通过。"


def test_correcting_an_unrequested_test_claim_in_a_capability_answer_is_finish_only():
    model = FakeModel([proposal("所有测试已通过。"), proposal("我可以写代码、解释报错。")])
    result = AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=8).execute(
        replace(REQUEST, query="你会干什么？"))
    assert len(model.messages) == 2 and model.tool_lists[-1] == []
    assert result.final_report == "我可以写代码、解释报错。"


@pytest.mark.parametrize("result", [{"returncode": 1}, {"data": {"exit_code": 2}}, {"status": "failed"}])
def test_command_failure_cannot_be_overridden_by_a_success_wrapper(result):
    obs = [{"tool_name": "run_test", "tool_call_id": "test-1", "status": "succeeded", "result": result}]
    checked = verify_completion(assemble_context({}, 4000), "所有测试已通过。",
                                tool_observations=obs)
    assert "UNVERIFIED_TEST_CLAIM" in checked.reason_codes


@pytest.mark.parametrize(("argv", "accepted"), [
    (["python", "-m", "pytest", "tests"], True),
    (["npm", "test"], False),
    (["npm.cmd", "run", "test"], False),
])
def test_named_test_command_must_match_the_recorded_runner(argv, accepted):
    obs = [{"tool_name": "run_test", "status": "succeeded",
            "result": {"data": {"argv": argv, "returncode": 0}}}]
    checked = verify_completion(assemble_context({}, 4000), "我已运行 pytest 并确认测试通过。",
                                requested_tools=requested_operations("请运行 pytest。"), tool_observations=obs)
    assert checked.accepted is accepted
    if not accepted:
        assert "EXECUTION_NOT_OBSERVED" in checked.reason_codes
        assert "REQUESTED_TEST_NOT_VERIFIED" in checked.reason_codes


def test_failed_requested_test_can_be_reported_without_claiming_success_or_retrying():
    obs = [{"tool_name": "run_test", "tool_call_id": "test-1", "status": "failed",
            "result": {"returncode": 1}}]
    checked = verify_completion(assemble_context({"dynamic_observations": obs}, 4000), "测试失败。",
                                tool_observations=obs, requested_tools=requested_operations("运行测试"))
    assert checked.accepted
    assert "REQUESTED_TEST_FAILED" in checked.notes


def test_a_successful_test_cannot_turn_an_unperformed_file_change_into_a_partial_success():
    obs = [{"tool_name": "run_test", "tool_call_id": "test-1", "status": "succeeded",
            "result": {"returncode": 0}}]
    checked = verify_completion(assemble_context({}, 4000), "文件已修改。",
                                tool_observations=obs, requested_tools=requested_operations("修改文件并运行测试"), allow_partial=True)
    assert "REQUESTED_PATCH_NOT_VERIFIED" in checked.reason_codes


def test_public_outcome_reflects_guarded_delivery_in_the_event_and_final_result():
    model = FakeModel([proposal("已停在确认点。")])
    events = list(AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=1,
                              settings=Settings(_env_file=None, codeagent_response_guard=True))
                  .run(replace(REQUEST, query="你会干什么？")))
    answer = next(e.payload for e in events if e.event == "answer_generated")
    assert answer["completion_outcome"] == events[-1].payload["result"]["completion_outcome"] == "blocked"
    assert "已停在确认点" not in answer["final_answer"]


@pytest.mark.parametrize("ref", ["tool:missing", "diff:sha256:" + "a" * 64,
                                 "test:tests/test_app.py:sha256:" + "b" * 64,
                                 "build:console:sha256:" + "c" * 64])
def test_inline_tool_citation_must_resolve_but_citation_examples_are_allowed(ref):
    model = FakeModel([proposal(f"详见对应的结果 [{ref}]。"), proposal(f"示例格式是 `[{ref}]`。")])
    events = list(AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=8)
                  .run(replace(REQUEST, query="解释引用格式。")))
    rejected = [e.payload["verification"] for e in events if e.event == "verification_failed"]
    assert len(rejected) == 1
    assert "EVIDENCE_REF_NOT_OBSERVED" in rejected[0]["reason_codes"]
    assert events[-1].payload["result"]["completion_outcome"] == "direct"


@pytest.mark.parametrize("draft", [
    "我已经修改了 app.py。", "I updated app.py and saved the change.",
    "我已运行全部测试。", "I ran the tests.", "我已运行 pytest 并确认测试通过。", "已定位源码 `[tool:missing]`。",
])
def test_plain_prose_cannot_invent_an_action_or_hide_a_citation_with_formatting(draft):
    model = FakeModel([proposal(draft), proposal("我可以帮你写代码。")])
    events = list(AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=6)
                  .run(replace(REQUEST, query="你会干什么？")))
    assert any(e.event == "verification_failed" for e in events)
    assert not model.tool_lists[-1]
    assert events[-1].payload["result"]["final_report"] == "我可以帮你写代码。"


def test_successful_patch_to_a_different_file_does_not_satisfy_a_named_edit():
    model = FakeModel([tool_call("patch", "apply_patch", {"file_path": "app/main.py"}),
                       proposal("已修改 config.py。")])
    result = AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=2).execute(
        replace(REQUEST, query="请修改 config.py。"))
    assert result.state["completion_outcome"] == "blocked"


def test_diff_of_another_path_cannot_verify_the_patch():
    obs = [
        {"tool_name": "apply_patch", "status": "succeeded", "result": {"changed_files": ["/mnt/user-data/app.py"]}},
        {"tool_name": "git_diff", "status": "succeeded", "result": {"changed_files": [], "diff": "", "returncode": 0}},
        {"tool_name": "run_test", "status": "succeeded", "result": {"returncode": 0}},
    ]
    checked = verify_completion(assemble_context({}, 4000), "已修改 app.py。", tool_observations=obs)
    assert "PATCH_DIFF_NOT_VERIFIED" in checked.reason_codes


def test_editing_one_of_two_requested_files_cannot_confirm_both():
    obs = [{"tool_name": "apply_patch", "status": "succeeded", "result": {"changed_files": ["app.py"]}}]
    checked = verify_completion(assemble_context({}, 4000), "已修改 app.py 和 config.py。",
                                tool_observations=obs, requested_tools=requested_operations("修改 app.py 和 config.py。"),
                                allow_partial=True)
    assert "REQUESTED_PATCH_NOT_VERIFIED" in checked.reason_codes
    assert "EXECUTION_NOT_OBSERVED" in checked.reason_codes


def test_an_empty_lookup_receipt_cannot_confirm_a_cause():
    obs = [{"tool_name": "search_code", "tool_call_id": "read", "status": "succeeded", "result": {"hits": []}}]
    checked = verify_completion(assemble_context({"dynamic_observations": obs}, 4000),
                                "根因是缓存键碰撞。", tool_observations=obs, claimed_evidence_refs=["tool:read"])
    assert "UNGROUNDED_ROOT_CAUSE" in checked.reason_codes


def test_malformed_provider_response_during_correction_reports_the_protocol_error():
    class BadCorrection(FakeModel):
        def chat_with_tools(self, **kwargs):
            if not self.responses:
                raise ModelProtocolError("Invalid JSON.")
            return super().chat_with_tools(**kwargs)

    model = BadCorrection([proposal("测试已通过。")])
    result = AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=6).execute(
        replace(REQUEST, query="你会干什么？"))
    assert result.stop_reason == "invalid_model_output"


def test_nonzero_requested_check_can_finish_through_the_runtime():
    class FailedTest(RecordingGateway):
        def execute(self, request):
            return replace(super().execute(request), status="failed", result={"returncode": 1})

    gateway = FailedTest()
    model = FakeModel([tool_call("test", "run_test", {"test_target": "tests"}),
                       proposal("测试失败，需修复断言。")])
    result = AgentRuntime(model=model, gateway=gateway, max_turns=5).execute(
        replace(REQUEST, query="请运行测试。"))
    assert result.state["completion_outcome"] == "partial"
    assert len(gateway.calls) == 1 and not model.tool_lists[-1]


def test_missing_post_patch_checks_deliver_safe_partial_after_one_correction():
    model = FakeModel([tool_call("patch", "apply_patch", {"file_path": "app.py"})] +
                      [proposal("已修改 app.py。")] * 4)
    result = AgentRuntime(model=model, gateway=RecordingGateway(), max_turns=8).execute(REQUEST)
    assert result.state["completion_outcome"] == "partial"
    assert "已修改 app.py。" in result.final_report and "尚未核验修改差异" in result.final_report
    assert len(model.messages) == 3


def test_resume_does_not_grant_another_verification_continuation(durable_task):
    db, _, request = durable_task
    gateway = ToolPolicyGateway(db=db)
    wrong = proposal("所有测试已通过。")
    interrupt_at(AgentRuntime(model=FakeModel([wrong]), gateway=gateway, max_turns=8),
                 request, "verification_failed")
    model = FakeModel([wrong] * 7)
    result = AgentRuntime(model=model, gateway=gateway, max_turns=8).execute(request)
    assert len(model.messages) == 1
    assert result.state["completion_outcome"] == "blocked"
    assert "UNVERIFIED_TEST_CLAIM" in result.state["verification"]["reason_codes"]
    assert wrong.decision.final_answer not in result.final_report


@pytest.mark.parametrize("phase", ["verification_feedback", "model_decided", "tool_observed"])
def test_resume_old_feedback_that_already_scheduled_multiple_retries_without_another_model_call(durable_task, phase):
    db, task, request = durable_task
    gateway = ToolPolicyGateway(db=db)
    wrong = proposal("所有测试已通过。")
    interrupt_at(AgentRuntime(model=FakeModel([wrong]), gateway=gateway, max_turns=8),
                 request, "verification_failed")
    checkpoint = get_latest_task_checkpoint(db, task.id)
    state = deepcopy(checkpoint.state)
    state["dynamic_decisions"].append({**state["dynamic_decisions"][0], "turn": 2})
    state["next_turn"] = 3
    state["phase"] = phase
    if phase == "model_decided":
        pending = tool_call("third", "run_test", {"test_target": "tests"}).decision
        state["pending_decision"] = asdict(pending)
        state["dynamic_decisions"].append({"action": "call_tool", "model_tool_call_id": "third", "turn": 3})
    checkpoint.state = state
    db.commit()
    model = FakeModel([wrong])
    result = AgentRuntime(model=model, gateway=gateway, max_turns=8).execute(request)
    assert not model.messages
    assert result.state["completion_outcome"] == "blocked"
