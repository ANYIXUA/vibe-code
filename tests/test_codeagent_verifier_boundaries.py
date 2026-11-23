"""Ordinary prose must not become an execution claim; explicit facts still need evidence."""
from dataclasses import replace

import pytest

from app.db.models import CodeAgentToolCall
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_context import assemble_context
from app.services.codeagent_tool_claims import ToolExecutionClaim
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.codeagent_verifier import verify_completion
from app.services.model_gateway import ModelAgentResponse, ModelGateway
from test_codeagent_durable_execution import durable_task, ScriptedModel


pytestmark = pytest.mark.usefixtures("bound_test_runtime")

EXPENSE_ADVICE = (
    "可以先做一个轻量记账 APP。\n技术选型建议：\n"
    "- 后端：使用 Python + FastAPI。\n"
    "- 前端：使用 React Native。\n"
    "- 存储：使用 Firebase。\n"
    "- 接口：使用 API 对接。\n"
    "- 原型：使用 Figma。"
)
CAPABILITY_NOTE = (
    "**注意**：我可以直接给出代码和方案，但涉及实际仓库、数据、日志或执行结果时，"
    "必须通过原生工具调用取证，不能凭空声称编译、运行或测试通过。"
)


def verify(answer, **kwargs):
    context = assemble_context({"user_query": "给我一些开发建议"}, budget=4000)
    return verify_completion(context, answer, tool_observations=[], **kwargs)


@pytest.mark.parametrize("answer", [
    EXPENSE_ADVICE,
    "后端使用 Python，前端使用 React，数据使用 Firebase，原型使用 Figma。",
    "使用 Flutter 构建页面，通过 API 获取消费数据。",
    "使用 search_code 检索源码，再阅读对应文件。",
    "用 log_query 检索日志是排查问题的一种方法。",
    "The frontend uses React. The backend uses Python.",
    "我使用 React 实现了下面这个组件。\n```jsx\nexport default () => <p>记账</p>;\n```",
    "I used Svelte to implement this example.\n```js\nlet total = 0;\n```",
    "使用 API 返回 JSON 数据。",
    "如果我使用 Figma，就先做一版原型。",
    "如果已经调用 search_code，就检查返回结果。",
])
def test_advice_and_code_authoring_do_not_require_tool_execution(answer):
    result = verify(answer)
    assert result.accepted, result


@pytest.mark.parametrize("answer", [
    "测试通过后再发布。",
    "如果测试已通过，就可以继续构建。",
    "请确保所有测试通过。",
    "这段代码尚未运行，不能保证测试通过。",
    "没有证据表明测试已通过。",
    CAPABILITY_NOTE,
    "测试通过并不代表构建成功。",
    "构建成功后再部署。",
    "如果构建成功，就上传产物。",
    "如何确认构建成功？",
    "If all tests passed, deploy the app.",
    "Do not assume all tests passed.",
    "Wait until the build succeeded before deploying.",
    "示例：测试通过。",
    "例如：构建成功。",
    '示例输出：“测试已通过，构建成功。”',
    '> All tests passed.\n以上是示例日志。',
    '```python\nprint("测试通过，构建成功")\n```',
    "根因分析通常需要先收集日志，再验证假设。",
    "我们可以一起分析根因。",
    "目前无法确认根因。",
    "根因可能是网络超时，需要进一步核实。",
    "无法确认根因是网络超时。",
    "Root cause analysis starts with evidence collection.",
    "The root cause is still unknown.",
    "The root cause may be a network timeout.",
    "The root cause is probably a stale cache.",
    "The root cause is not yet confirmed.",
    "We cannot confirm that all tests passed.",
    "We are unable to confirm the root cause is a stale cache.",
    "We cannot confirm the root cause, which is still unknown.",
    "We cannot confirm the root cause, which may be a corrupt index.",
    "Example: All tests passed.",
    "示例：根因是缓存失效。",
    "查明根因需要证据。",
    "建议确保测试通过后再发布。",
    "验收标准：所有测试通过。",
])
def test_instructional_hypothetical_and_negative_results_are_not_execution_facts(answer):
    result = verify(answer)
    assert result.accepted, result


@pytest.mark.parametrize(("answer", "code"), [
    ("我已经调用了 search_code。", "TOOL_CLAIM_NOT_DECLARED"),
    ("我已执行 CustomTool。", "TOOL_CLAIM_NOT_DECLARED"),
    ("我通过 made_up_search 查询发现了 Index。", "TOOL_CLAIM_NOT_DECLARED"),
    ("我已运行 Python 并确认输出正确。", "TOOL_CLAIM_NOT_DECLARED"),
    ("我使用 Figma 工具完成了原型。", "TOOL_CLAIM_NOT_DECLARED"),
    ("使用 API 找到了消费记录。", "TOOL_CLAIM_NOT_DECLARED"),
    ("通过 CustomTool 成功查询到目标记录。", "TOOL_CLAIM_NOT_DECLARED"),
    ("All tests passed.", "UNVERIFIED_TEST_CLAIM"),
    ("测试已全部通过。", "UNVERIFIED_TEST_CLAIM"),
    ("当前测试已通过。", "UNVERIFIED_TEST_CLAIM"),
    (CAPABILITY_NOTE + "本次测试已通过。", "UNVERIFIED_TEST_CLAIM"),
    ("构建成功。", "UNVERIFIED_BUILD_CLAIM"),
    ("根因已经确认，是缓存失效。", "UNGROUNDED_ROOT_CAUSE"),
    ("根因是缓存失效。", "UNGROUNDED_ROOT_CAUSE"),
    ("根因已找到，是缓存失效。", "UNGROUNDED_ROOT_CAUSE"),
    ("已查明问题的根因：缓存失效。", "UNGROUNDED_ROOT_CAUSE"),
    ("当前根因已确认。", "UNGROUNDED_ROOT_CAUSE"),
    ("The root cause is a stale cache.", "UNGROUNDED_ROOT_CAUSE"),
    ("建议先运行测试，但是所有测试已通过。", "UNVERIFIED_TEST_CLAIM"),
    ("如果构建成功就部署，但构建已经成功。", "UNVERIFIED_BUILD_CLAIM"),
    ('示例：“测试通过。”但本次测试已通过。', "UNVERIFIED_TEST_CLAIM"),
    ("按照你的建议修改后测试已全部通过。", "UNVERIFIED_TEST_CLAIM"),
    ('示例：“测试通过。”本次测试已通过。', "UNVERIFIED_TEST_CLAIM"),
    ('示例：“根因是网络。”本次根因是缓存失效。', "UNGROUNDED_ROOT_CAUSE"),
    ('Example: "All tests passed." All tests passed.', "UNVERIFIED_TEST_CLAIM"),
    ('示例：“我已调用 log_query。”本次我已调用 search_code。', "TOOL_CLAIM_NOT_DECLARED"),
    ('Example: "I called log_query." I called search_code.', "TOOL_CLAIM_NOT_DECLARED"),
    ("I did not rerun checks because all tests passed.", "UNVERIFIED_TEST_CLAIM"),
    ('示例：“根因是缓存。”但根因已确认。', "UNGROUNDED_ROOT_CAUSE"),
    ("根因尚未确认，不过根因是缓存失效。", "UNGROUNDED_ROOT_CAUSE"),
    (EXPENSE_ADVICE + "\n我已调用 search_code。", "TOOL_CLAIM_NOT_DECLARED"),
])
def test_explicit_facts_and_later_assertions_still_require_evidence(answer, code):
    result = verify(answer)
    assert not result.accepted
    assert code in result.reason_codes, result


@pytest.mark.parametrize("allow_partial", [False, True])
def test_unconfirmed_diagnosis_cannot_hide_a_later_confirmed_cause(allow_partial):
    result = verify("目前无法确认根因，但根因已找到。", allow_partial=allow_partial)
    assert "UNGROUNDED_ROOT_CAUSE" in result.reason_codes


def test_masked_examples_preserve_actual_claim_binding_offsets():
    text = "我通过 search_code 查到 Index。"
    answer = '示例：“测试通过。”\n```text\n构建成功。\n```\n' + text
    observations = [{
        "tool_call_id": "read-1", "tool_name": "search_code", "status": "succeeded",
        "result": {"hits": [{"path": "app/main.py", "content": "class Index: pass"}]},
    }]
    result = verify_completion(assemble_context({}, budget=4000), answer,
        tool_observations=observations,
        tool_claims=(ToolExecutionClaim(text, "search_code", "read-1", "found", ("tool:read-1",)),))
    assert result.accepted, result


def test_structured_claim_cannot_use_advice_as_evidence():
    result = verify("建议使用 Figma。", tool_claims=(ToolExecutionClaim(
        "建议使用 Figma。", "Figma", "invented-call", "executed",
    ),))
    assert "TOOL_CLAIM_CALL_NOT_OBSERVED" in result.reason_codes


@pytest.mark.parametrize("answer", [
    EXPENSE_ADVICE,
    "下面给出实现示例。\n```python\nprint('测试通过')\n```\n测试通过后再发布。",
    "根因分析需要先收集日志，目前无法确认具体根因。",
])
def test_runtime_delivers_ordinary_answer_in_one_turn_without_tool_calls(durable_task, answer):
    db, task, request = durable_task
    query = "我想构建一个APP，用于记录日常的消费，你有什么好的建议？"
    task.topic = query
    db.commit()
    response = ModelAgentResponse(ModelGateway._parse_agent_decision({"content": answer}), "test", {})

    events = list(AgentRuntime(gateway=ToolPolicyGateway(db=db),
        model=ScriptedModel([response]), max_turns=1).run(replace(request, query=query)))

    assert not any(event.event == "verification_failed" for event in events)
    db.refresh(task)
    assert task.status == "completed"
    assert task.final_report == answer
    assert db.query(CodeAgentToolCall).count() == 0
    assert sum(event.event == "model_decision" for event in events) == 1


@pytest.mark.parametrize("answer", [
    "我已调用 CustomTool 并查到了消费记录。",
    '示例：“测试通过。”本次测试已通过。',
    "目前无法确认根因，但根因已找到。",
])
def test_runtime_does_not_deliver_fabricated_execution_or_results(durable_task, answer):
    db, task, request = durable_task
    response = ModelAgentResponse(ModelGateway._parse_agent_decision({"content": answer}), "test", {})
    events = list(AgentRuntime(gateway=ToolPolicyGateway(db=db),
        model=ScriptedModel([response]), max_turns=1).run(request))

    assert any(event.event == "verification_failed" for event in events)
    assert not any(event.event == "answer_generated" for event in events)
    assert events[-1].event == "failed"
    db.refresh(task)
    # The Worker owns persisting failure; Runtime must never mark this completed.
    assert task.status != "completed"
    assert not task.final_report
    assert db.query(CodeAgentToolCall).count() == 0
