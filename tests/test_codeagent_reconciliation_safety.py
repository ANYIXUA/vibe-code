from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.db.models import (
    CodeAgentSideEffectReceipt, CodeAgentTask, CodeAgentTaskDispatchOutbox,
    CodeAgentTaskEvent, CodeAgentToolCall,
)
from app.services import codeagent_side_effects as effects
from app.services.codeagent_context_trust import evaluate_context_trust
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from test_codeagent_side_effects import (
    EffectProvider, adapter, approve_and_execute, effect_db, effect_request,
)


def unknown_operation(db):
    provider = EffectProvider(lose_response=True)
    request = effect_request(db)
    gateway = ToolPolicyGateway(db=db, mcp_call=provider,
        side_effect_adapters={"apply_patch": adapter(provider)})
    assert approve_and_execute(db, gateway, request).status == "manual_review"
    return request, provider


def successful_lookup(result=None):
    return effects.SideEffectAdapter(lambda request, task: "change:C-1:patch:v1",
        lookup=lambda key, context: MCPToolResult("apply_patch", {}, "success",
            {"summary": "Provider committed"} if result is None else result))


def definite_failure_lookup(*, retry_safe=False):
    return effects.SideEffectAdapter(lambda request, task: "change:C-1:patch:v1",
        lookup=lambda key, context: MCPToolResult("apply_patch", {}, "failed", {
            "status": "failed", "summary": "Provider rejected before commit",
            "error_code": "definite_failure", "retry_safe": retry_safe,
        }))


@pytest.mark.parametrize("retry_safe", [False, True])
def test_definite_failure_reconciles_shared_key_once_without_resend(effect_db, retry_safe):
    db = effect_db
    first, provider = unknown_operation(db)
    adapters = {"apply_patch": definite_failure_lookup(retry_safe=retry_safe)}
    gateway = ToolPolicyGateway(db=db, mcp_call=provider, side_effect_adapters=adapters)
    second = effect_request(db)
    assert approve_and_execute(db, gateway, second).status == "manual_review"

    assert effects.reconcile_side_effects(db, adapters=adapters) == {
        "repaired": 1, "manual_review": 0, "skipped": 0,
    }
    receipt = db.query(CodeAgentSideEffectReceipt).one()
    assert receipt.status == "failed"
    assert receipt.result["retry_safe"] is retry_safe
    assert receipt.error_message
    calls = db.query(CodeAgentToolCall).all()
    assert len(calls) == 2
    assert all(call.status == "failed" and call.result_summary == receipt.result
               and call.error_message == receipt.error_message for call in calls)
    assert db.query(CodeAgentTask).filter_by(status="queued").count() == 2
    assert db.query(CodeAgentTaskDispatchOutbox).filter_by(status="pending").count() == 2
    events = db.query(CodeAgentTaskEvent).filter_by(event="tool_reconciled").all()
    assert len(events) == 2
    assert {event.payload["outcome"] for event in events} == {"failed"}

    assert effects.reconcile_side_effects(db, adapters=adapters)["repaired"] == 0
    assert db.query(CodeAgentTaskEvent).filter_by(event="tool_reconciled").count() == 2
    assert db.query(CodeAgentTaskDispatchOutbox).filter_by(status="pending").count() == 2
    # Neither the original call nor another task with the same business key
    # receives permission to send again, even when the provider says retry_safe.
    assert gateway.execute(first).status == "failed"
    assert gateway.execute(second).status == "failed"
    assert approve_and_execute(db, gateway, effect_request(db)).status == "failed"
    assert provider.effects == 1


@pytest.mark.parametrize("task_state", ["cancelled", "failed", "completed", "replacement", "cancel_requested"])
def test_definite_failure_preserves_facts_without_advancing_terminal_or_owned_task(effect_db, task_state):
    db = effect_db
    request, provider = unknown_operation(db)
    task = db.get(CodeAgentTask, request.context.task_id)
    task.status = "running" if task_state in {"replacement", "cancel_requested"} else task_state
    task.execution_claim_id = "replacement-worker" if task.status == "running" else None
    if task_state == "cancel_requested":
        task.cancel_requested_at = datetime.now(timezone.utc)
    db.commit()
    original = (task.status, task.execution_claim_id, task.state_version)

    assert effects.reconcile_side_effects(db,
        adapters={"apply_patch": definite_failure_lookup()})["repaired"] == 1
    db.refresh(task)
    assert (task.status, task.execution_claim_id, task.state_version) == original
    assert db.query(CodeAgentSideEffectReceipt).one().status == "failed"
    assert db.query(CodeAgentToolCall).one().status == "failed"
    assert db.query(CodeAgentTaskEvent).filter_by(event="tool_reconciled").count() == 1
    assert db.query(CodeAgentTaskDispatchOutbox).count() == 0
    assert provider.effects == 1


@pytest.mark.parametrize("answer_kind", ["arbitrary_failed", "unknown", "timeout"])
def test_unconfirmed_lookup_keeps_unknown_and_never_resends(effect_db, answer_kind):
    from threading import Event
    db = effect_db
    request, provider = unknown_operation(db)
    finished = Event()
    def lookup(key, context):
        if answer_kind == "timeout":
            finished.wait(1)
            return MCPToolResult("apply_patch", {}, "failed", {"error_code": "definite_failure"})
        return MCPToolResult("apply_patch", {}, "failed", {
            "summary": "Could not establish operation outcome",
            "error_code": "provider_timeout" if answer_kind == "unknown" else "provider_failed",
        })
    adapters = {"apply_patch": effects.SideEffectAdapter(
        lambda request, task: "change:C-1:patch:v1", lookup=lookup, lookup_timeout_seconds=0.01)}
    try:
        assert effects.reconcile_side_effects(db, adapters=adapters)["manual_review"] == 1
    finally:
        finished.set()
    assert db.query(CodeAgentSideEffectReceipt).one().status == "outcome_unknown"
    assert db.query(CodeAgentToolCall).one().status == "outcome_unknown"
    assert db.query(CodeAgentTask).one().status == "waiting_confirmation"
    assert ToolPolicyGateway(db=db, mcp_call=provider, side_effect_adapters=adapters).execute(request).status == "manual_review"
    assert provider.effects == 1


@pytest.mark.parametrize("cancel_requested", [False, True])
def test_unknown_lookup_never_clears_replacement_or_cancelling_owner(effect_db, cancel_requested):
    db = effect_db
    request, provider = unknown_operation(db)
    task = db.get(CodeAgentTask, request.context.task_id)
    task.status, task.execution_claim_id = "running", "replacement-worker"
    if cancel_requested:
        task.cancel_requested_at = datetime.now(timezone.utc)
    db.commit()
    assert effects.reconcile_side_effects(db, adapters={})["manual_review"] == 1
    db.refresh(task)
    assert (task.status, task.execution_claim_id) == ("running", "replacement-worker")
    assert db.query(CodeAgentSideEffectReceipt).one().status == "outcome_unknown"
    assert provider.effects == 1


def test_manual_review_does_not_mutate_cancellation_intent(effect_db):
    db = effect_db
    request, _ = unknown_operation(db)
    task = db.get(CodeAgentTask, request.context.task_id)
    task.status, task.execution_claim_id = "running", "worker"
    task.cancel_requested_at = datetime.now(timezone.utc)
    db.commit()
    effects.pause_for_manual_review(db, db.query(CodeAgentToolCall).one(),
        expected_task_claim_id="worker")
    db.commit()
    db.refresh(task)
    assert (task.status, task.execution_claim_id) == ("running", "worker")


def test_reconciliation_bounds_results_before_persistence(effect_db):
    db = effect_db
    unknown_operation(db)
    counts = effects.reconcile_side_effects(db, adapters={"apply_patch": successful_lookup(
        {"summary": "X" * 200000})})
    assert counts["repaired"] == 1
    call = db.query(CodeAgentToolCall).one()
    receipt = db.query(CodeAgentSideEffectReceipt).one()
    assert len(json.dumps(call.result_summary).encode()) <= 16384
    assert receipt.result == call.result_summary
    assert call.result_summary["result_truncated"] is True


@pytest.mark.parametrize("trust", ["trusted", "untrusted", "blocked"])
def test_reconciliation_preserves_trust_policy(effect_db, bound_test_runtime, tmp_path, trust):
    db = effect_db
    request, provider = unknown_operation(db)
    policy = tmp_path / "trusted-data.json"
    policy.write_text(json.dumps({"version": "20260811-01", "default_result_trust": "untrusted",
        "tools": [{"tool": "apply_patch", "result_trust": trust, "reason": "Test provenance rule"}]}),
        encoding="utf-8")
    bound_test_runtime.settings.codeagent_context_trust_enabled = True
    bound_test_runtime.settings.trusted_data_policy_path = str(policy)
    effects.reconcile_side_effects(db, adapters={"apply_patch": successful_lookup(
        {"summary": "Provider committed", "private_payload": "must disappear when blocked"})})
    call = db.query(CodeAgentToolCall).one()
    receipt = db.query(CodeAgentSideEffectReceipt).one()
    assert call.result_trust == receipt.result_trust == trust
    assert evaluate_context_trust(db, request.context.task_id).context_is_trusted is (trust == "trusted")
    if trust == "blocked":
        assert "private_payload" not in call.result_summary
        assert call.result_summary["status"] == "blocked"
    assert provider.effects == 1


def test_reconciliation_policy_unavailable_keeps_unknown_result(effect_db, bound_test_runtime, tmp_path):
    db = effect_db
    unknown_operation(db)
    bound_test_runtime.settings.codeagent_context_trust_enabled = True
    bound_test_runtime.settings.trusted_data_policy_path = str(tmp_path / "missing-policy.json")
    counts = effects.reconcile_side_effects(db, adapters={"apply_patch": successful_lookup()})
    assert counts["manual_review"] == 1
    assert db.query(CodeAgentToolCall).one().status == "outcome_unknown"
    assert db.query(CodeAgentSideEffectReceipt).one().status == "outcome_unknown"
    assert db.query(CodeAgentTask).one().status == "waiting_confirmation"


@pytest.mark.parametrize("changed_fact", ["source_terminal", "receipt_source", "receipt_key", "fresh_execution"])
def test_reconciliation_rechecks_source_and_receipt_after_lookup(effect_db, monkeypatch, changed_fact):
    db = effect_db
    unknown_operation(db)
    def lookup_after_concurrent_change(adapter, key, context):
        receipt = db.query(CodeAgentSideEffectReceipt).one()
        if changed_fact == "source_terminal":
            db.query(CodeAgentToolCall).one().status = "canceled"
        elif changed_fact == "receipt_source":
            receipt.source_tool_call_id = None
        elif changed_fact == "receipt_key":
            receipt.operation_key = "replacement-operation"
        else:
            receipt.status = "executing"
            receipt.updated_at = datetime.now(timezone.utc)
        db.commit()
        return MCPToolResult("apply_patch", {}, "success", {"summary": "Stale provider answer"})
    monkeypatch.setattr(effects, "_lookup", lookup_after_concurrent_change)
    counts = effects.reconcile_side_effects(db, adapters={"apply_patch": successful_lookup()})
    assert counts["skipped"] == 1
    assert counts["repaired"] == 0
    assert db.query(CodeAgentSideEffectReceipt).one().status != "succeeded"
    assert db.query(CodeAgentTask).one().status == "waiting_confirmation"


def test_stale_pause_cannot_clear_replacement_task_owner(effect_db):
    db = effect_db
    unknown_operation(db)
    task = db.query(CodeAgentTask).one()
    task.status, task.execution_claim_id = "running", "replacement-worker"
    db.commit()
    effects.pause_for_manual_review(db, db.query(CodeAgentToolCall).one(),
        expected_task_claim_id="obsolete-worker")
    db.commit()
    db.refresh(task)
    assert task.status == "running"
    assert task.execution_claim_id == "replacement-worker"


def test_reconciliation_locks_tasks_before_receipt_and_call(effect_db):
    db = effect_db
    unknown_operation(db)
    locks = []
    def capture_locks(execute_state):
        statement = execute_state.statement
        if execute_state.is_select and getattr(statement, "_for_update_arg", None) is not None:
            locks.extend(table.name for table in statement.get_final_froms())
    event.listen(db, "do_orm_execute", capture_locks)
    try:
        effects.reconcile_side_effects(db, adapters={"apply_patch": successful_lookup()})
    finally:
        event.remove(db, "do_orm_execute", capture_locks)
    assert locks[0] == "codeagent_tasks"
    assert locks.index("codeagent_tasks") < locks.index("codeagent_side_effect_receipts")
    assert locks.index("codeagent_side_effect_receipts") < locks.index("codeagent_tool_calls")


def test_command_receipt_survives_a_replayed_patch_in_same_task(effect_db):
    db = effect_db
    sent = []
    def provider(name, arguments):
        sent.append(name)
        return MCPToolResult(name, {}, "success", {"summary": "Completed once"})
    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    first = effect_request(db)
    assert approve_and_execute(db, gateway, first).status == "succeeded"
    first_test = replace(first, tool_call_id=str(uuid4()), tool_name="run_test",
                         arguments={"test_target": "tests/test_app.py"})
    assert approve_and_execute(db, gateway, first_test).status == "succeeded"
    replay = replace(first, tool_call_id=str(uuid4()))
    assert approve_and_execute(db, gateway, replay).status == "succeeded"
    replay_test = replace(replay, tool_call_id=str(uuid4()), tool_name="run_test",
                          arguments={"test_target": "tests/test_app.py"})
    assert approve_and_execute(db, gateway, replay_test).status == "succeeded"
    assert sent == ["apply_patch", "run_test"]


def test_default_patch_operations_distinguish_tasks_sharing_workspace(effect_db):
    db = effect_db
    workspace = {"text": "old"}
    sent = []
    def provider(name, arguments):
        assert workspace["text"] == arguments["old_text"]
        workspace["text"] = arguments["new_text"]
        sent.append((arguments["old_text"], arguments["new_text"]))
        return MCPToolResult(name, {}, "success", {"summary": "Patch committed"})
    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    binding = None
    for old_text, new_text in [("old", "new"), ("new", "old"), ("old", "new")]:
        request = effect_request(db)
        task = db.get(CodeAgentTask, request.context.task_id)
        binding = binding or task.sandbox_binding_id
        task.sandbox_binding_id = binding
        db.commit()
        request = replace(request, arguments={**request.arguments,
            "old_text": old_text, "new_text": new_text})
        assert approve_and_execute(db, gateway, request).status == "succeeded"
    assert workspace["text"] == "new"
    assert sent == [("old", "new"), ("new", "old"), ("old", "new")]
