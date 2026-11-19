"""Exercise context projection through durable execution and checkpoint resume."""
from copy import deepcopy
from dataclasses import replace
import json

import pytest

from app.core.config import Settings
from app.db.models import CodeAgentTask, CodeAgentTaskCheckpoint, CodeAgentTaskEvent, CodeAgentToolCall
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_context_builder import ContextBuilder, estimate_message_tokens
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from test_codeagent_durable_execution import durable_task, ScriptedModel, SourceProvider, interrupt_at, model_tool
from test_codeagent_dynamic_loop import REQUEST, FakeModel, RecordingGateway, finish, tool_call


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


@pytest.mark.parametrize("legacy", [False, True])
def test_follow_up_model_receives_its_conversation_and_keeps_it_after_resume(durable_task, legacy):
    db, task, request = durable_task
    earlier = CodeAgentTask(session_id=task.session_id, requested_by="alice", tenant_id="tenant-a",
        permission_tags=["public"], topic="Which interface fails?", status="completed",
        final_report="The import endpoint fails.")
    db.add(earlier)
    db.flush()
    parent = CodeAgentTask(session_id=task.session_id, requested_by="alice", tenant_id="tenant-a",
        permission_tags=["public"], topic="What status does it return?", status="completed",
        final_report="422 for missing file. password=secret123", parent_task_id=earlier.id)
    sibling = CodeAgentTask(session_id=task.session_id, requested_by="alice", tenant_id="tenant-a",
        permission_tags=["public"], topic="Unrelated branch", status="completed", parent_task_id=earlier.id)
    db.add_all([parent, sibling])
    db.flush()
    task.parent_task_id = parent.id
    db.commit()

    provider = SourceProvider()
    first = FakeModel([model_tool()])
    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    interrupt_at(AgentRuntime(gateway=gateway, model=first), request, "tool_call_completed")
    if legacy:
        checkpoint = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
            CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
        state = dict(checkpoint.state)
        state.pop("context_budget_tokens")
        state["conversation_history"] = state["conversation_history"][-1:]
        checkpoint.state = state
        db.commit()
    second = FakeModel([finish(evidence_refs=("tool:model-read",), answer="I would supply the file.")])
    AgentRuntime(gateway=gateway, model=second).execute(request)

    expected = [
        {"question": "Which interface fails?", "answer": "The import endpoint fails."},
        {"question": "What status does it return?", "answer": "422 for missing file. password=[REDACTED]"},
    ]
    for call in (first.messages[0], second.messages[0]):
        history = next(message for message in call if "untrusted_conversation_history" in message["content"])
        assert history["role"] == "user"
        assert json.loads(history["content"])["untrusted_conversation_history"] == expected
        assert call[1] == {"role": "user", "content": request.query}
        assert "Unrelated branch" not in str(call)
        assert "secret123" not in str(call)


@pytest.mark.parametrize("parent_web_search", [True, False])
def test_repeat_web_search_uses_only_the_previous_explicit_search_topic(durable_task, parent_web_search):
    db, task, request = durable_task
    topic = "当前主流的 Agent 框架"
    parent = CodeAgentTask(session_id=task.session_id, requested_by=task.requested_by, tenant_id=task.tenant_id,
        permission_tags=task.permission_tags, topic=topic, status="completed", web_search=parent_web_search)
    db.add(parent)
    db.flush()
    task.parent_task_id = parent.id
    task.topic = "重新检索一下"
    task.web_search = True
    db.commit()

    queries = []

    def provider(name, arguments):
        assert name == "web_search_engine"
        queries.append(arguments["query"])
        return MCPToolResult(name, arguments, "success", {"result_count": 0, "results": []})

    request = replace(request, query=task.topic, user_role="admin", web_search=True)
    model = FakeModel([finish(answer="现有资料有限。", evidence_refs=(), reason_codes=())])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model).execute(request)

    assert result.stop_reason == "completed"
    assert queries == ([topic] if parent_web_search else [])
    if not parent_web_search:
        assert "请告诉我想重新检索的主题" in result.final_report
        assert not model.messages


@pytest.mark.parametrize("resume_budget, effective_budget, legacy", [
    (8000, 4000, False),
    (3500, 3500, False),
    (6000, 6000, True),
])
def test_resume_rebuilds_context_without_pruning_durable_messages_results_or_events(
    durable_task, resume_budget, effective_budget, legacy,
):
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
    assert saved.state.get("context_budget_tokens") == 4000
    if legacy:
        saved.state = {key: value for key, value in saved.state.items()
                       if key not in {"context_budget_tokens", "conversation_history"}}
        db.commit()
    original_event_ids = [e.id for e in db.query(CodeAgentTaskEvent).filter_by(task_id=task.id)]
    assert len(original_messages) == 6
    assert "x" * 6000 in original_messages[-1]["content"]

    model = FakeModel([finish(evidence_refs=("tool:second",), answer="Observed source is available.")])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model,
                          context_builder=ContextBuilder(budget_tokens=resume_budget,
                              max_observation_bytes=1024, recent_group_limit=1)).execute(request)
    assert result.stop_reason == "completed"
    assert [m["tool_call_id"] for m in model.messages[0] if m["role"] == "tool"] == ["second"]
    assert "untrusted_execution_summary" in model.messages[0][2]["content"]
    assert "x" * 6000 not in str(model.messages)
    latest = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
        CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    assert latest.state.get("context_budget_tokens") == effective_budget
    assert estimate_message_tokens(model.messages[0]) <= effective_budget
    assert latest.state["messages"] == original_messages
    assert len(latest.state["dynamic_observations"]) == 2
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).count() == 2
    assert all(c.result_summary["blob"] == "x" * 6000
               for c in db.query(CodeAgentToolCall).filter_by(task_id=task.id))
    assert set(original_event_ids) <= {e.id for e in db.query(CodeAgentTaskEvent).filter_by(task_id=task.id)}
    assert len(provider_calls) == 2


def test_follow_up_inherits_the_parent_budget_and_compresses_history_by_size(durable_task):
    db, task, request = durable_task
    parent = None
    for index in range(6):
        parent = CodeAgentTask(session_id=task.session_id, requested_by="alice", tenant_id="tenant-a",
            permission_tags=["public"], topic=f"Previous question {index + 1}", status="completed",
            final_report="Earlier finding", parent_task_id=parent.id if parent else None)
        db.add(parent)
        db.flush()
    # Run the most recent parent through the actual runtime to record its admitted budget.
    parent.status = "running"
    parent.execution_claim_id = "claim-parent"
    task.parent_task_id = parent.id
    db.commit()
    answer = "Latest finding: missing field. " + "细节" * 3000 + " End of the latest finding."
    gateway = ToolPolicyGateway(db=db, mcp_call=SourceProvider())
    parent_request = replace(request, task_id=parent.id, query=parent.topic, execution_claim_id="claim-parent")
    parent_model = FakeModel([model_tool(), finish(evidence_refs=("tool:model-read",), answer=answer)])
    assert AgentRuntime(gateway=gateway, model=parent_model,
        context_builder=ContextBuilder(budget_tokens=4000)).execute(parent_request).stop_reason == "completed"

    model = FakeModel([model_tool()])
    interrupt_at(AgentRuntime(gateway=gateway, model=model,
        context_builder=ContextBuilder(budget_tokens=8000)), request, "tool_call_completed")
    checkpoint = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
        CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    assert checkpoint.state.get("context_budget_tokens") == 4000
    call = model.messages[0]
    history = next(message for message in call if "untrusted_conversation_history" in message["content"])
    turns = json.loads(history["content"])["untrusted_conversation_history"]
    assert [turn["question"] for turn in turns] == [f"Previous question {i}" for i in range(1, 7)]
    assert "Latest finding: missing field." in turns[-1]["answer"]
    assert "End of the latest finding." in turns[-1]["answer"]
    assert len(turns[-1]["answer"]) < len(answer)
    assert estimate_message_tokens(call) <= 4000
    assert db.get(CodeAgentTask, parent.id).final_report == answer


def test_runtime_stops_before_dispatch_when_mandatory_context_cannot_fit():
    model = FakeModel([])
    result = AgentRuntime(gateway=RecordingGateway(), model=model,
        settings=Settings(_env_file=None, codeagent_agent_context_budget_tokens=256)).execute(REQUEST)
    assert result.stop_reason == "context_budget_exceeded"
    assert model.messages == []


def test_invalid_resumed_tool_history_fails_without_erasing_audit(durable_task):
    db, task, request = durable_task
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
