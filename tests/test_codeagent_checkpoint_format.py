"""Only versioned runtime snapshots may resume persisted execution."""
from copy import deepcopy
from dataclasses import replace

import pytest

from app.db.models import CodeAgentTaskCheckpoint, CodeAgentToolCall
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_call_store import transition_tool_call
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall
from test_codeagent_durable_execution import (
    ScriptedModel, SourceProvider, durable_task, interrupt_at, model_tool,
)
from test_codeagent_side_effects import EffectProvider, adapter


@pytest.mark.parametrize("shape", ["unversioned", "empty", "null", "list", "string", "false"])
def test_existing_unversioned_checkpoint_cannot_restart_execution(durable_task, shape):
    db, task, request = durable_task
    provider = SourceProvider()
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                             model=ScriptedModel([model_tool()])), request, "model_decision")
    checkpoint = db.query(CodeAgentTaskCheckpoint).order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    if shape == "unversioned":
        state = dict(checkpoint.state)
        state.pop("snapshot_version")
    else:
        state = {"empty": {}, "null": None, "list": [], "string": "old snapshot", "false": False}[shape]
    checkpoint.state = state
    db.commit()
    before_count = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).count()

    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                          model=ScriptedModel([])).execute(request)

    assert result.stop_reason == "invalid_checkpoint"
    assert provider.calls == 0
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).count() == 0
    assert db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).count() == before_count
    db.refresh(checkpoint)
    assert checkpoint.state == state


@pytest.mark.parametrize("shape", ["missing_version", "approval_only"])
def test_approved_legacy_checkpoint_is_rejected_without_sending_effect(durable_task, shape):
    db, task, request = durable_task
    task.permission_tags = ["public", "workspace:read", "workspace:write", "workspace:execute"]
    db.commit()
    request = replace(request, permission_tags=tuple(task.permission_tags))
    provider = EffectProvider()
    gateway = ToolPolicyGateway(db=db, mcp_call=provider, side_effect_adapters={"apply_patch": adapter(provider)})
    patch = ModelAgentResponse(AgentDecision("call_tool", ("APPLY_CHANGE",), (), "Apply patch",
        ModelToolCall("model-patch", "apply_patch", {
            "file_path": "/mnt/user-data/app.py", "old_text": "old", "new_text": "new",
        }), None), "test", {})
    assert AgentRuntime(gateway=gateway, model=ScriptedModel([patch])).execute(request).stop_reason == "waiting_confirmation"
    checkpoint = db.query(CodeAgentTaskCheckpoint).order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    state = dict(checkpoint.state)
    omitted = ("snapshot_version",) if shape == "missing_version" else (
        "snapshot_version", "identity", "messages", "pending_decision", "next_turn", "elapsed_seconds", "phase",
    )
    for field in omitted:
        state.pop(field, None)
    checkpoint.state = state
    db.commit()
    call = db.query(CodeAgentToolCall).filter_by(task_id=task.id).one()
    transition_tool_call(db, tenant_id=task.tenant_id, task_id=task.id, tool_call_id=call.tool_call_id,
                         expected_status="waiting_confirmation", next_status="approved")
    task.status, task.execution_claim_id = "running", "after-approval"
    db.commit()
    before_count = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).count()

    result = AgentRuntime(gateway=gateway, model=ScriptedModel([])).execute(
        replace(request, execution_claim_id="after-approval"))

    assert result.stop_reason == "invalid_checkpoint"
    assert provider.effects == 0
    db.refresh(call)
    assert call.status == "approved"
    assert db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).count() == before_count
    db.refresh(checkpoint)
    assert checkpoint.state == state


def test_versioned_snapshot_resumes_after_recoverable_read_failure(durable_task):
    db, task, request = durable_task
    calls = []

    def provider(name, arguments):
        calls.append(dict(arguments))
        if arguments["file_path"] == "app/routers/codeagent.py":
            return MCPToolResult(name, arguments, "failed", {"summary": "file_path does not exist: app/routers/codeagent.py"})
        return MCPToolResult(name, arguments, "success", {
            "summary": "source loaded", "path": "app/api/routes/code_agent.py",
        })

    def read(call_id, path):
        return ModelAgentResponse(AgentDecision("call_tool", ("NEED_SOURCE",), (), "Read source",
            ModelToolCall(call_id, "view_source_code", {"file_path": path, "line_start": 1, "line_end": 100}),
            None), "test", {})

    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    interrupt_at(AgentRuntime(gateway=gateway,
        model=ScriptedModel([read("wrong-read", "app/routers/codeagent.py")])), request, "tool_call_completed")
    answer = ModelAgentResponse(AgentDecision("finish", ("SOURCE_VERIFIED",), ("tool:correct-read",),
        "Source inspected", None, "Recovered source inspection."), "test", {})

    class RecordingModel(ScriptedModel):
        messages = None

        def chat_with_tools(self, **kwargs):
            if self.messages is None:
                self.messages = deepcopy(kwargs["messages"])
            return super().chat_with_tools(**kwargs)

    model = RecordingModel([read("correct-read", "app/api/routes/code_agent.py"), answer])
    result = AgentRuntime(gateway=gateway, model=model).execute(request)

    assert result.stop_reason == "completed"
    assert [call["file_path"] for call in calls] == ["app/routers/codeagent.py", "app/api/routes/code_agent.py"]
    assert [item["status"] for item in result.state["tool_results"]] == ["failed", "succeeded"]
    assert "file_path does not exist" in str(model.messages[-1]["content"])
