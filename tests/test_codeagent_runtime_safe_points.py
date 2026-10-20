"""Business cancellation boundaries must work without the outer event pump."""
from contextlib import closing
from dataclasses import replace

import pytest

from app.db.models import CodeAgentTask, CodeAgentTaskCheckpoint, CodeAgentTaskEvent, CodeAgentToolCall
from app.services import persistence
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.model_gateway import ModelGatewayError
from test_codeagent_agent_runtime import FinishModel
from test_codeagent_durable_execution import (
    ScriptedModel, SourceProvider, durable_task, model_finish, model_tool,
)


def _dynamic_events(runtime, request, checkpoint_state=None):
    # Initialize the public run contract, then exercise business boundaries
    # independently of run()'s additional checks around next(iterator).
    with closing(runtime.run(request)) as setup:
        assert next(setup).event == "workflow_started"
    return runtime._run_dynamic(request, runtime.model, checkpoint_state)


def _advance_to(events, name):
    for event in events:
        if event.event == name:
            return event
    pytest.fail(f"Missing event: {name}")


def _assert_cancelled(events):
    remaining = list(events)
    assert [event.event for event in remaining] == ["cancelled"]
    assert remaining[0].payload["stop_reason"] == "cancelled"


@pytest.mark.parametrize("outcome", [
    "success", "invalid_response", "provider_error", "value_error",
    "type_error", "attribute_error", "model_timeout", "deadline",
])
def test_cancel_after_model_stops_before_validation_or_decision_commit(durable_task, outcome):
    db, task, request = durable_task
    now = [0.0]

    class CancellingModel:
        def chat_with_tools(self, **kwargs):
            persistence.request_codeagent_task_cancel(db, task)
            if outcome == "provider_error":
                raise ModelGatewayError("Provider timed out", code="model_timeout")
            errors = {"value_error": ValueError, "type_error": TypeError, "attribute_error": AttributeError}
            if outcome in errors:
                raise errors[outcome]("Invalid model response")
            if outcome in {"model_timeout", "deadline"}:
                now[0] = 20.0
            return object() if outcome == "invalid_response" else model_tool()

    provider = SourceProvider()
    runtime = AgentRuntime(
        gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=CancellingModel(),
        clock=lambda: now[0], model_timeout_seconds=10 if outcome == "model_timeout" else 100,
        total_timeout_seconds=10 if outcome == "deadline" else 100,
    )
    events = list(_dynamic_events(runtime, request))

    assert events[-1].event == "cancelled"
    assert not any(event.event == "model_decision" for event in events)
    assert db.query(CodeAgentTaskEvent).filter_by(task_id=task.id, event="model_decision").count() == 0
    assert {row.state["phase"] for row in db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id)} == {"initialized"}
    assert provider.calls == 0
    db.refresh(task)
    assert task.status == "cancelled"


@pytest.mark.parametrize("next_stage", ["tool", "verifier"])
def test_cancel_at_decision_stage_boundary_stops_before_next_stage(durable_task, monkeypatch, next_stage):
    db, task, request = durable_task
    model = ScriptedModel([model_tool()]) if next_stage == "tool" else FinishModel()
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model)
    monkeypatch.setattr(runtime, "_verify_dynamic_completion", lambda *args: pytest.fail("Verifier ran after cancellation"))

    with closing(_dynamic_events(runtime, request)) as events:
        _advance_to(events, "model_decision")
        persistence.request_codeagent_task_cancel(db, task)
        _assert_cancelled(events)

    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).count() == 0


@pytest.mark.parametrize("accepted", [False, True])
def test_cancel_after_verifier_stops_before_feedback_or_answer(durable_task, monkeypatch, accepted):
    db, task, request = durable_task
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=FinishModel())
    verify = runtime._verify_dynamic_completion

    def cancelling_verify(*args):
        result = verify(*args)
        persistence.request_codeagent_task_cancel(db, task)
        return replace(result, accepted=accepted,
                       required_next_actions=() if accepted else ("inspect_source",))

    monkeypatch.setattr(runtime, "_verify_dynamic_completion", cancelling_verify)
    with closing(_dynamic_events(runtime, request)) as events:
        _advance_to(events, "model_decision")
        _assert_cancelled(events)


@pytest.mark.parametrize("resumed", [False, True])
def test_cancel_immediately_before_tool_never_enters_gateway(durable_task, monkeypatch, resumed):
    db, task, request = durable_task
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=ScriptedModel([model_tool()]))
    checkpoint = None
    if resumed:
        with closing(_dynamic_events(runtime, request)) as events:
            _advance_to(events, "model_decision")
            checkpoint = runtime._execution_snapshot
        runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=ScriptedModel([]))
    monkeypatch.setattr(runtime.gateway, "execute", lambda request: pytest.fail("Gateway ran after cancellation"))

    with closing(_dynamic_events(runtime, request, checkpoint)) as events:
        _advance_to(events, "tool_call_started")
        persistence.request_codeagent_task_cancel(db, task)
        _assert_cancelled(events)

    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).count() == 0


@pytest.mark.parametrize("boundary", ["dynamic_loop_started", "tool_call_completed"])
def test_cancel_at_round_start_prevents_another_model_call(durable_task, boundary):
    db, task, request = durable_task

    class CountingModel(ScriptedModel):
        calls = 0

        def chat_with_tools(self, **kwargs):
            self.calls += 1
            return super().chat_with_tools(**kwargs)

    model = CountingModel([model_tool(), model_finish()])
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=SourceProvider()), model=model)

    with closing(_dynamic_events(runtime, request)) as events:
        _advance_to(events, boundary)
        persistence.request_codeagent_task_cancel(db, task)
        _assert_cancelled(events)

    assert model.calls == (0 if boundary == "dynamic_loop_started" else 1)


@pytest.mark.parametrize("entrypoint", ["inner", "run", "execute"])
def test_cancel_during_tool_keeps_committed_provider_fact(durable_task, entrypoint):
    db, task, request = durable_task
    provider = SourceProvider()

    def cancelling_provider(name, arguments):
        persistence.request_codeagent_task_cancel(db, task)
        return provider(name, arguments)

    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=cancelling_provider),
                           model=ScriptedModel([model_tool()]))
    if entrypoint == "execute":
        assert runtime.execute(request).stop_reason == "cancelled"
    else:
        events = list(_dynamic_events(runtime, request) if entrypoint == "inner" else runtime.run(request))
        assert events[-1].event == "cancelled"

    # A separate session must see the tool result even after task cancellation.
    with type(db)(bind=db.get_bind()) as reader:
        ledger = reader.query(CodeAgentToolCall).filter_by(task_id=task.id).one()
        assert ledger.status == "succeeded"
        assert ledger.result_summary["path"] == "app/main.py"
        assert reader.get(CodeAgentTask, task.id).status == "cancelled"
    assert provider.calls == 1
