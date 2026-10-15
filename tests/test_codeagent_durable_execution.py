from __future__ import annotations

from dataclasses import replace

import pytest

from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask, CodeAgentTaskCheckpoint, CodeAgentToolCall
from app.services.codeagent_agent_runtime import AgentRunRequest, AgentRuntime
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


class ScriptedModel:
    def __init__(self, responses):
        self.responses = list(responses)

    def chat_with_tools(self, **kwargs):
        if not self.responses:
            raise AssertionError("Recovery requested an already persisted model decision")
        return self.responses.pop(0)


class SourceProvider:
    def __init__(self):
        self.calls = 0

    def __call__(self, name, arguments):
        self.calls += 1
        return MCPToolResult(
            name, arguments, "success",
            {"path": "app/main.py", "summary": "Index is defined in app/main.py"},
        )


def model_tool():
    return ModelAgentResponse(
        AgentDecision("call_tool", ("NEED_SOURCE",), (), "Inspect source",
                      ModelToolCall("model-read", "search_code", {"query": "Index"}), None),
        "test-model", {},
    )


def model_finish():
    return ModelAgentResponse(
        AgentDecision("finish", ("SOURCE_VERIFIED",), ("tool:model-read",),
                      "Source inspected", None, "Recovered source inspection."),
        "test-model", {},
    )


@pytest.fixture
def durable_task(bound_test_runtime):
    Base.metadata.create_all(bound_test_runtime.engine)
    with bound_test_runtime.session_factory() as db:
        session = ChatSession(owner_username="alice", tenant_id="tenant-a")
        db.add(session)
        db.flush()
        task = CodeAgentTask(
            session_id=session.id, requested_by="alice", tenant_id="tenant-a",
            permission_tags=["public"], topic="Inspect Index", agent_name="general",
            status="running", execution_claim_id="claim-a",
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        request = AgentRunRequest(
            task.id, task.session_id, task.tenant_id, ("public",), task.topic,
            "alice", "developer", "general", execution_claim_id="claim-a",
        )
        yield db, task, request


def interrupt_at(runtime, request, event_name):
    events = runtime.run(request)
    try:
        for event in events:
            if event.event == event_name:
                return
    finally:
        events.close()
    raise AssertionError(f"Missing interruption point: {event_name}")


def test_resume_after_tool_commit_preserves_evidence_without_repeating_tool(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    interrupt_at(
        AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                     model=ScriptedModel([model_tool(), model_finish()])),
        request, "tool_call_completed",
    )
    assert db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).count() > 0

    result = AgentRuntime(
        gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([model_finish()]),
    ).execute(request)

    assert result.stop_reason == "completed"
    assert result.final_report == "Recovered source inspection."
    assert len(result.state["tool_results"]) == 1
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).count() == 1
    assert provider.calls == 1


def test_resume_pending_model_decision_executes_tool_before_next_model_call(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    interrupt_at(
        AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                     model=ScriptedModel([model_tool()])),
        request, "model_decision",
    )
    assert db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).count() > 0
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).count() == 0

    result = AgentRuntime(
        gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([model_finish()]),
    ).execute(request)

    assert result.stop_reason == "completed"
    assert [item["turn"] for item in result.state["decision_trace"]] == [1, 2]
    assert provider.calls == 1


def test_final_turn_restriction_survives_crash_after_model_decision(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    late = ModelAgentResponse(AgentDecision('call_tool', ('NEED_SOURCE',), (), 'Another source',
        ModelToolCall('late-read', 'search_code', {'query': 'Another'}), None), 'test-model', {})
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                           model=ScriptedModel([model_tool(), late]), max_turns=2)
    events = runtime.run(request)
    try:
        for event in events:
            if event.event == 'model_decision' and event.payload['turn'] == 2:
                break
        else:
            pytest.fail('Final model decision was not saved')
    finally:
        events.close()
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([]), max_turns=2).execute(request)
    assert result.stop_reason == 'max_turns'
    assert provider.calls == 1
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).count() == 1


def test_no_progress_closure_and_policy_survive_worker_restart(durable_task):
    from app.core.config import Settings
    from app.services.codeagent_execution_store import load_runtime_checkpoint
    db, task, request = durable_task
    provider = SourceProvider()
    def next_tool(number):
        return replace(model_tool(), decision=replace(model_tool().decision,
            tool_call=ModelToolCall(f'read-{number}', 'search_code', {'query': f'query-{number}'})))
    active = Settings(_env_file=None, codeagent_max_agent_turns=12, codeagent_agent_soft_turns=4,
                      codeagent_agent_no_progress_turns=2, model_task_token_budget=10000)
    # First evidence is new; the next two observations repeat it.
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), settings=active,
                           model=ScriptedModel([next_tool(1), next_tool(2), next_tool(3), next_tool(4)]))
    events = runtime.run(request)
    try:
        for event in events:
            if event.event == 'model_decision' and event.payload['turn'] == 4:
                assert event.payload['finalization_only'] is True
                assert event.payload['finalization_reason'] == 'no_progress'
                break
        else:
            pytest.fail('No persisted no-progress decision')
    finally:
        events.close()
    # Loosening process settings cannot reopen a persisted finalization decision.
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                          settings=active.model_copy(update={'codeagent_max_agent_turns': 24,
                              'codeagent_agent_no_progress_turns': 10, 'model_task_token_budget': 100000}),
                          model=ScriptedModel([])).execute(request)
    assert result.stop_reason == 'no_progress' and provider.calls == 3
    saved = load_runtime_checkpoint(db, request)
    assert saved['loop_policy']['turns']['hard_turns'] == 12
    assert saved['loop_policy']['task_token_budget'] == 10000


def test_extended_turn_limit_survives_restart_without_repeating_model_or_tool(durable_task):
    from app.core.config import Settings
    db, task, request = durable_task
    provider = SourceProvider()
    late = replace(model_tool(), decision=replace(model_tool().decision,
                   tool_call=ModelToolCall('next-read', 'search_code', {'query': 'another'})))
    active = Settings(_env_file=None, codeagent_max_agent_turns=6, codeagent_agent_soft_turns=2,
                      codeagent_agent_turn_extension=2)
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), settings=active,
                           model=ScriptedModel([model_tool(), late]))
    events = runtime.run(request)
    try:
        for event in events:
            if event.event == 'model_decision' and event.payload['turn'] == 2:
                assert event.payload['turn_limit'] == 4
                break
        else:
            pytest.fail('No extended decision')
    finally:
        events.close()
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), settings=active,
                          model=ScriptedModel([model_finish()])).execute(request)
    assert result.stop_reason == 'completed' and provider.calls == 2
    assert [item['turn'] for item in result.state['decision_trace']] == [1, 2, 3]


def test_budget_policy_is_persisted_before_first_external_model_call(durable_task):
    from app.core.config import Settings
    db, task, request = durable_task
    class InterruptedProvider:
        def chat_with_tools(self, **kwargs):
            saved = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).order_by(
                CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
            assert saved is not None and saved.state['phase'] == 'initialized'
            assert saved.state['loop_policy']['task_token_budget'] == 10000
            raise RuntimeError('simulated provider response loss')
    active = Settings(_env_file=None, model_task_token_budget=10000)
    with pytest.raises(RuntimeError, match='simulated provider response loss'):
        AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=SourceProvider()),
                     model=InterruptedProvider(), settings=active).execute(request)
    final = replace(model_finish(), decision=replace(model_finish().decision, evidence_refs=()))
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=SourceProvider()),
                           model=ScriptedModel([final]),
                           settings=active.model_copy(update={'model_task_token_budget': 100000}))
    result = runtime.execute(request)
    assert result.stop_reason == 'completed' and runtime._task_token_budget == 10000


@pytest.mark.parametrize('invalid', [None, True, {'turns': {}}, {'turns': {'hard_turns': 500}}])
def test_corrupt_loop_policy_rejected_before_model_or_tool(durable_task, invalid):
    db, task, request = durable_task
    provider = SourceProvider()
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                 model=ScriptedModel([model_tool()])), request, 'model_decision')
    checkpoint = db.query(CodeAgentTaskCheckpoint).order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    # Use finite invalid JSON numbers so PostgreSQL can store the test fixture.
    if invalid is None:
        invalid = {'turns': dict(checkpoint.state['loop_policy']['turns']),
                   'deadline_seconds': -1, 'task_token_budget': 1, 'task_cost_budget': 0}
    checkpoint.state = dict(checkpoint.state, loop_policy=invalid)
    db.commit()
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=ScriptedModel([])).execute(request)
    assert result.stop_reason == 'invalid_checkpoint' and provider.calls == 0


def test_existing_pending_tool_decision_retains_its_execution_contract(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([model_tool()]), max_turns=8), request, 'model_decision')
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([]), max_turns=1).execute(request)
    assert result.stop_reason == 'max_turns'
    assert provider.calls == 1


def test_terminal_checkpoint_recovery_does_not_call_model_or_tool(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    first = AgentRuntime(
        gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([model_tool(), model_finish()]),
    ).execute(request)
    assert db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).count() > 0

    replay = AgentRuntime(
        gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=ScriptedModel([]),
    ).execute(request)

    assert replay.final_report == first.final_report
    assert replay.stop_reason == "completed"
    assert provider.calls == 1
    from app.db.models import ChatMessage
    assert db.query(ChatMessage).filter_by(session_id=task.session_id, role="assistant").count() == 1


def test_checkpoint_write_rejects_obsolete_execution_claim(durable_task):
    db, task, request = durable_task
    task.execution_claim_id = "replacement-claim"
    db.commit()
    provider = SourceProvider()
    result = AgentRuntime(
        gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=ScriptedModel([model_tool()]),
    ).execute(request)

    assert result.stop_reason == "execution_claim_lost"
    assert db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).count() == 0
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).count() == 0
    assert provider.calls == 0


def test_checkpoint_identity_mismatch_cannot_reuse_another_request(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    interrupt_at(
        AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                     model=ScriptedModel([model_tool()])),
        request, "model_decision",
    )
    assert db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).count() > 0
    result = AgentRuntime(
        gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=ScriptedModel([]),
    ).execute(replace(request, query="A different task"))
    assert result.stop_reason == "invalid_checkpoint"
    assert provider.calls == 0


@pytest.mark.parametrize("corruption", ["decision", "foreign_observation", "result"])
def test_corrupt_checkpoint_is_rejected_before_continuing(durable_task, corruption):
    db, task, request = durable_task
    provider = SourceProvider()
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([model_tool(), model_finish()])), request, "tool_call_completed")
    checkpoint = db.query(CodeAgentTaskCheckpoint).order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    state = dict(checkpoint.state)
    if corruption == "decision":
        state["pending_decision"] = {"action": "call_tool"}
    elif corruption == "foreign_observation":
        state["dynamic_observations"] = [{**state["dynamic_observations"][0], "tool_call_id": "foreign-call"}]
    else:
        state["dynamic_observations"] = [{**state["dynamic_observations"][0], "result": {"summary": "forged evidence"}}]
    checkpoint.state = state
    db.commit()
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                          model=ScriptedModel([model_finish()])).execute(request)
    assert result.stop_reason == "invalid_checkpoint"
    assert provider.calls == 1


def test_resumption_does_not_reset_consumed_turn_budget(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    # Model a preexisting checkpoint that already consumed the configured
    # resume budget; fresh one-turn runs now reserve their only turn to answer.
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([model_tool()]), max_turns=2), request, "tool_call_completed")
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                          model=ScriptedModel([]), max_turns=1).execute(request)
    assert result.stop_reason == "max_turns"
    assert provider.calls == 1


def test_resumption_preserves_consumed_execution_deadline(durable_task):
    db, task, request = durable_task
    elapsed = [0.0]
    provider = SourceProvider()
    def slow_tool(name, arguments):
        elapsed[0] += 12
        return provider(name, arguments)
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=slow_tool),
        model=ScriptedModel([model_tool()]), clock=lambda: elapsed[0], total_timeout_seconds=10),
        request, "tool_call_completed")
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([]), clock=lambda: 1000.0, total_timeout_seconds=10).execute(request)
    assert result.stop_reason == "deadline_exceeded"
    assert provider.calls == 1


def test_replacement_worker_can_repeat_unfinished_read_without_repeating_model_decision(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    def crash(name, arguments):
        provider(name, arguments)
        raise SystemExit("worker terminated before persisting read result")
    with pytest.raises(SystemExit):
        AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=crash),
                     model=ScriptedModel([model_tool()])).execute(request)
    db.rollback()
    task.execution_claim_id = "replacement-reader"
    db.commit()
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
        model=ScriptedModel([model_finish()])).execute(replace(request, execution_claim_id="replacement-reader"))
    assert result.stop_reason == "completed"
    assert provider.calls == 2
    assert db.query(CodeAgentToolCall).one().status == "succeeded"


@pytest.mark.parametrize("legacy_checkpoint", [False, True])
def test_half_success_runtime_continues_after_lookup_without_repeating_effect(durable_task, legacy_checkpoint):
    from app.services.codeagent_side_effects import reconcile_side_effects
    from app.services.codeagent_tool_call_store import transition_tool_call
    from test_codeagent_side_effects import EffectProvider, adapter
    db, task, request = durable_task
    task.permission_tags = ["public", "workspace:read", "workspace:write", "workspace:execute"]
    db.commit()
    request = replace(request, permission_tags=tuple(task.permission_tags))
    provider = EffectProvider(lose_response=True)
    adapters = {"apply_patch": adapter(provider)}
    patch = ModelAgentResponse(AgentDecision("call_tool", ("APPLY_CHANGE",), (), "Apply patch",
        ModelToolCall("model-patch", "apply_patch", {"file_path": "/mnt/user-data/app.py", "old_text": "old", "new_text": "new"}), None), "test", {})
    def tools(name, arguments):
        if name == "apply_patch":
            return provider(name, arguments)
        return MCPToolResult(name, arguments, "success", {"summary": "Verification completed", "exit_code": 0})
    gateway = ToolPolicyGateway(db=db, mcp_call=tools, side_effect_adapters=adapters)
    first = AgentRuntime(gateway=gateway, model=ScriptedModel([patch])).execute(request)
    assert first.stop_reason == "waiting_confirmation"
    checkpoint = db.query(CodeAgentTaskCheckpoint).order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    if legacy_checkpoint:
        state = dict(checkpoint.state)
        for key in ("snapshot_version", "identity", "messages", "pending_decision", "next_turn", "elapsed_seconds", "phase"):
            state.pop(key, None)
        checkpoint.state = state
        db.commit()
    call = db.query(CodeAgentToolCall).one()
    transition_tool_call(db, tenant_id=task.tenant_id, task_id=task.id, tool_call_id=call.tool_call_id,
        expected_status="waiting_confirmation", next_status="approved")
    task.status, task.execution_claim_id = "running", "after-approval"
    db.commit()
    request = replace(request, execution_claim_id="after-approval")
    second = AgentRuntime(gateway=gateway, model=ScriptedModel([])).execute(request)
    assert second.stop_reason == "manual_review"
    assert provider.effects == 1
    assert reconcile_side_effects(db, adapters=adapters)["repaired"] == 1
    task.status, task.execution_claim_id = "running", "after-lookup"
    db.commit()
    request = replace(request, execution_claim_id="after-lookup")
    finish = ModelAgentResponse(AgentDecision("finish", ("TOOL_SUCCESS",), ("tool:model-patch",),
        "Patch verified", None, "Patch committed."), "test", {})
    diff = ModelAgentResponse(AgentDecision("call_tool", ("VERIFY_PATCH",), (), "Inspect diff",
        ModelToolCall("model-diff", "git_diff", {}), None), "test", {})
    test = ModelAgentResponse(AgentDecision("call_tool", ("VERIFY_PATCH",), (), "Run tests",
        ModelToolCall("model-test", "run_test", {"test_target": "tests/test_app.py"}), None), "test", {})
    verifying = AgentRuntime(gateway=gateway, model=ScriptedModel([diff, test])).execute(request)
    assert verifying.stop_reason == "waiting_confirmation"
    test_call = db.query(CodeAgentToolCall).filter_by(tool_name="run_test").one()
    transition_tool_call(db, tenant_id=task.tenant_id, task_id=task.id, tool_call_id=test_call.tool_call_id,
        expected_status="waiting_confirmation", next_status="approved")
    task.status, task.execution_claim_id = "running", "after-test-approval"
    db.commit()
    request = replace(request, execution_claim_id="after-test-approval")
    final = AgentRuntime(gateway=gateway, model=ScriptedModel([finish])).execute(request)
    assert final.stop_reason == "completed"
    assert provider.effects == 1
