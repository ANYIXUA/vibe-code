"""在真实 Runtime、PostgreSQL 账本与 checkpoint 上验证声明门禁。"""
from copy import deepcopy
from dataclasses import asdict, replace
import json

import pytest

from app.db.models import CodeAgentTask, CodeAgentTaskCheckpoint, CodeAgentToolCall
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.model_gateway import ModelAgentResponse, ModelGateway
from app.services.codeagent_tool_claims import ToolExecutionClaim, verify_tool_claims
from test_codeagent_durable_execution import (
    ScriptedModel, SourceProvider, durable_task, interrupt_at, model_tool,
)
from test_codeagent_side_effects import (
    effect_db, effect_request, approve_and_execute, EffectProvider, adapter,
)


ANSWER = "我通过 search_code 查询发现 Index。"


def final_response(*, declared=True, claim_type="found"):
    if not declared:
        message = {"content": ANSWER}
    else:
        message = {"content": json.dumps({
            "action": "finish", "reason_codes": [], "evidence_refs": [],
            "decision_summary": "Report inspection", "tool_call": None,
            "final_answer": ANSWER, "tool_claims": [{
                "text": ANSWER, "tool_name": "search_code", "tool_call_id": "model-read",
                "claim_type": claim_type, "evidence_refs": ["tool:model-read"],
            }],
        })}
    return ModelAgentResponse(ModelGateway._parse_agent_decision(message), "test", {})


class RecordingModel(ScriptedModel):
    def __init__(self, responses):
        super().__init__(responses)
        self.histories = []

    def chat_with_tools(self, **kwargs):
        self.histories.append(deepcopy(kwargs["messages"]))
        return super().chat_with_tools(**kwargs)


def test_runtime_saves_python_example_without_a_tool_call(durable_task):
    db, task, request = durable_task
    query = "用python写一个快速排序"
    task.topic = query
    db.commit()
    answer = (
        "下面用 Python 实现快速排序。\n\n"
        "```python\n"
        "def quicksort(values):\n"
        "    if len(values) <= 1:\n"
        "        return list(values)\n"
        "    pivot = values[0]\n"
        "    left = [value for value in values[1:] if value < pivot]\n"
        "    right = [value for value in values[1:] if value >= pivot]\n"
        "    return quicksort(left) + [pivot] + quicksort(right)\n"
        "```"
    )
    response = ModelAgentResponse(ModelGateway._parse_agent_decision({"content": answer}), "test", {})
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=ScriptedModel([response]), max_turns=1)

    result = runtime.execute(replace(request, query=query))

    assert result.stop_reason == "completed"
    db.refresh(task)
    assert task.status == "completed"
    assert task.final_report == answer
    assert db.query(CodeAgentToolCall).count() == 0


def test_language_followups_keep_algorithm_history_without_requiring_tool_evidence(durable_task):
    db, task, request = durable_task
    turns = [
        ("用 Python 写一个冒泡排序", "下面用 Python 实现冒泡排序。\n```python\ndef bubble_sort(values):\n"
         "    for end in range(len(values) - 1, 0, -1):\n"
         "        for i in range(end):\n"
         "            if values[i] > values[i + 1]:\n"
         "                values[i], values[i + 1] = values[i + 1], values[i]\n    return values\n```"),
        ("再用 Java 写", "下面使用 Java 编写冒泡排序。\n```java\nstatic void bubbleSort(int[] values) {\n"
         "    for (int end = values.length - 1; end > 0; end--)\n"
         "        for (int i = 0; i < end; i++)\n"
         "            if (values[i] > values[i + 1]) {\n"
         "                int temp = values[i]; values[i] = values[i + 1]; values[i + 1] = temp;\n    }\n}\n```"),
        ("那用golang怎么实现呢", "使用 Go 的实现如下。\n```go\nfunc bubbleSort(values []int) {\n"
         "    for end := len(values) - 1; end > 0; end-- {\n"
         "        for i := 0; i < end; i++ {\n"
         "            if values[i] > values[i+1] {\n"
         "                values[i], values[i+1] = values[i+1], values[i]\n            }\n        }\n    }\n}\n```"),
    ]
    for index, (query, answer) in enumerate(turns):
        if index:
            parent = task
            task = CodeAgentTask(
                parent_task_id=parent.id, sandbox_binding_id=parent.sandbox_binding_id,
                session_id=parent.session_id, requested_by=parent.requested_by, tenant_id=parent.tenant_id,
                permission_tags=parent.permission_tags, topic=query, agent_name="general",
                status="running", execution_claim_id=f"language-{index}",
            )
            db.add(task)
        task.topic = query
        db.commit()
        response = ModelAgentResponse(ModelGateway._parse_agent_decision({"content": answer}), "test", {})
        model = RecordingModel([response])
        result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model, max_turns=1).execute(
            replace(request, task_id=task.id, query=query, execution_claim_id=task.execution_claim_id))

        assert result.stop_reason == "completed"
        db.refresh(task)
        assert task.final_report == answer
        if index:
            histories = [json.loads(message["content"]) for message in model.histories[0]
                         if message["role"] == "user" and "untrusted_conversation_history" in message["content"]]
            assert histories[0]["untrusted_conversation_history"][-1]["answer"] == turns[index - 1][1]
    assert db.query(CodeAgentToolCall).count() == 0


def test_runtime_repairs_undeclared_assertion_without_reexecuting_tool(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    model = RecordingModel([model_tool(), final_response(declared=False), final_response()])
    events = list(AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model).run(request))
    failures = [event for event in events if event.event == "verification_failed"]
    assert len(failures) == 1
    assert "TOOL_CLAIM_NOT_DECLARED" in failures[0].payload["verification"]["reason_codes"]
    final = next(event for event in events if event.event == "answer_generated")
    assert final.payload["final_answer"] == ANSWER
    assert "tool_claims" not in final.payload["final_answer"]
    assert provider.calls == 1
    assert "tool_claims" in str(model.histories[-1][-1])
    db.refresh(task)
    assert task.status == "completed"
    assert task.final_report == ANSWER


def test_runtime_never_accepts_claim_without_actual_tool_call(durable_task):
    db, task, request = durable_task
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=SourceProvider()),
                          model=ScriptedModel([final_response()]), max_turns=1).execute(request)
    assert result.stop_reason == "verification_failed"
    assert "TOOL_CLAIM_CALL_NOT_OBSERVED" in result.state["verification"]["reason_codes"]
    assert db.query(CodeAgentToolCall).count() == 0


@pytest.mark.parametrize("phase", ["tool_call_completed", "model_decision"])
def test_claim_binding_survives_checkpoint_recovery(durable_task, phase):
    db, task, request = durable_task
    provider = SourceProvider()
    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    responses = [model_tool(), final_response()]
    events = AgentRuntime(gateway=gateway, model=ScriptedModel(responses)).run(request)
    try:
        for event in events:
            if event.event == phase and (phase != "model_decision" or event.payload["turn"] == 2):
                break
        else:
            pytest.fail("Missing interruption point")
    finally:
        events.close()
    resumed_model = ScriptedModel([final_response()] if phase == "tool_call_completed" else [])
    result = AgentRuntime(gateway=gateway, model=resumed_model).execute(request)
    assert result.stop_reason == "completed"
    assert result.final_report == ANSWER
    assert result.state["decision_trace"][-1]["tool_claims"][0]["tool_call_id"] == "model-read"
    assert provider.calls == 1
    assert db.query(CodeAgentToolCall).count() == 1


def test_checkpoint_cannot_upgrade_failed_call_to_success(durable_task):
    db, task, request = durable_task

    def provider(name, arguments):
        return MCPToolResult(name, arguments, "failed", {
            "summary": "query failed", "hits": [{"path": "app/main.py", "content": "Index"}],
        })

    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    interrupt_at(AgentRuntime(gateway=gateway, model=ScriptedModel([model_tool()])), request, "tool_call_completed")
    checkpoint = db.query(CodeAgentTaskCheckpoint).order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    state = deepcopy(checkpoint.state)
    state["dynamic_observations"][0]["status"] = "succeeded"
    checkpoint.state = state
    db.commit()
    assert db.query(CodeAgentToolCall).one().status == "failed"

    result = AgentRuntime(gateway=gateway, model=ScriptedModel([final_response()])).execute(request)
    assert result.stop_reason == "invalid_checkpoint"


def test_real_approved_gateway_result_can_support_success_claim(effect_db):
    provider = EffectProvider()
    gateway = ToolPolicyGateway(db=effect_db, mcp_call=provider,
                               side_effect_adapters={"apply_patch": adapter(provider)})
    request = effect_request(effect_db)
    observed = approve_and_execute(effect_db, gateway, request)
    text = "我已经成功执行 apply_patch。"
    claims = (ToolExecutionClaim(text, "apply_patch", request.tool_call_id, "succeeded"),)
    reasons, missing, actions = verify_tool_claims(text, claims, [asdict(observed)])
    assert not reasons
    assert not missing
    assert not actions
