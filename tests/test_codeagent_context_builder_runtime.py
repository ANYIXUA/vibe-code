"""Exercise context projection through durable execution and checkpoint resume."""
from copy import deepcopy

import pytest

from app.core.config import Settings
from app.db.models import CodeAgentTaskCheckpoint, CodeAgentTaskEvent, CodeAgentToolCall
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_context_builder import ContextBuilder
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from test_codeagent_durable_execution import durable_task, ScriptedModel
from test_codeagent_dynamic_loop import REQUEST, FakeModel, RecordingGateway, finish, tool_call


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


def test_resume_rebuilds_context_without_pruning_durable_messages_results_or_events(durable_task):
    db, task, request = durable_task
    provider_calls = []

    def provider(name, arguments):
        provider_calls.append(arguments)
        return MCPToolResult(name, arguments, "success", {
            "summary": "Observed source", "path": "app/main.py", "blob": "x" * 6000})

    builder = ContextBuilder(budget_tokens=4000, max_observation_bytes=1024, recent_group_limit=1)
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([tool_call("first", "search_code", {"query": "first"}),
                             tool_call("second", "search_code", {"query": "second"})]),
        context_builder=builder)
    events = runtime.run(request)
    completed = 0
    try:
        for event in events:
            completed += event.event == "tool_call_completed"
            if completed == 2:
                break
    finally:
        events.close()
    saved = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
        CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    original_messages = deepcopy(saved.state["messages"])
    original_event_ids = [e.id for e in db.query(CodeAgentTaskEvent).filter_by(task_id=task.id)]
    assert len(original_messages) == 6
    assert "x" * 6000 in original_messages[-1]["content"]

    model = FakeModel([finish(evidence_refs=("tool:second",), answer="Observed source is available.")])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model,
                          context_builder=builder).execute(request)
    assert result.stop_reason == "completed"
    assert [m["tool_call_id"] for m in model.messages[0] if m["role"] == "tool"] == ["second"]
    assert "untrusted_execution_summary" in model.messages[0][2]["content"]
    assert "x" * 6000 not in str(model.messages)
    latest = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
        CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    assert latest.state["messages"] == original_messages
    assert len(latest.state["dynamic_observations"]) == 2
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).count() == 2
    assert all(c.result_summary["blob"] == "x" * 6000
               for c in db.query(CodeAgentToolCall).filter_by(task_id=task.id))
    assert set(original_event_ids) <= {e.id for e in db.query(CodeAgentTaskEvent).filter_by(task_id=task.id)}
    assert len(provider_calls) == 2


def test_runtime_stops_before_dispatch_when_mandatory_context_cannot_fit():
    model = FakeModel([])
    result = AgentRuntime(gateway=RecordingGateway(), model=model,
        settings=Settings(_env_file=None, codeagent_agent_context_budget_tokens=256)).execute(REQUEST)
    assert result.stop_reason == "context_budget_exceeded"
    assert model.messages == []


def test_invalid_resumed_tool_history_fails_without_erasing_audit(durable_task):
    db, task, request = durable_task
    from test_codeagent_durable_execution import SourceProvider, interrupt_at, model_tool
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=SourceProvider()),
                             model=ScriptedModel([model_tool()])), request, "tool_call_completed")
    checkpoint = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
        CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    corrupted = deepcopy(checkpoint.state)
    corrupted["messages"][-1]["tool_call_id"] = "unrelated"
    checkpoint.state = corrupted
    db.commit()
    count = db.query(CodeAgentTaskEvent).filter_by(task_id=task.id).count()
    model = FakeModel([])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model).execute(request)
    assert result.stop_reason == "invalid_context"
    assert model.messages == []
    assert db.query(CodeAgentTaskEvent).filter_by(task_id=task.id).count() >= count
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).count() == 1
