from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import pytest

from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask, CodeAgentToolCall
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_call_store import transition_tool_call
from app.services.codeagent_tool_gateway import ToolCallContext, ToolCallRequest, ToolPolicyGateway


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


class EffectProvider:
    def __init__(self, *, lose_response=False):
        self.effects = 0
        self.lose_response = lose_response

    def __call__(self, name, arguments):
        self.effects += 1
        if self.lose_response:
            raise ConnectionError("response lost after provider commit")
        return self.lookup("change:C-1:patch:v1", None)

    def lookup(self, key, context):
        return MCPToolResult("apply_patch", {}, "success", {
            "summary": "Patch committed", "operation_id": "C-1", "changed": True,
        }) if self.effects else None


@pytest.fixture
def effect_db(bound_test_runtime):
    Base.metadata.create_all(bound_test_runtime.engine)
    with bound_test_runtime.session_factory() as db:
        yield db


def effect_request(db, *, tenant="tenant-a", new_text="new"):
    session = ChatSession(owner_username="alice", tenant_id=tenant)
    db.add(session)
    db.flush()
    task = CodeAgentTask(
        session_id=session.id, requested_by="alice", tenant_id=tenant,
        permission_tags=["public", "workspace:write"], agent_name="general", topic="Apply patch",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return ToolCallRequest(
        str(uuid4()),
        ToolCallContext(task.id, session.id, tenant, tuple(task.permission_tags),
                        "alice", "developer", "general"),
        "apply_patch", {"file_path": "/mnt/user-data/app.py", "old_text": "old", "new_text": new_text},
    )


def approve_and_execute(db, gateway, request):
    waiting = gateway.execute(request)
    assert waiting.status == "waiting_confirmation"
    transition_tool_call(
        db, tenant_id=request.context.tenant_id, task_id=request.context.task_id,
        tool_call_id=request.tool_call_id, expected_status="waiting_confirmation", next_status="approved",
    )
    return gateway.execute(request)


def adapter(provider, *, lookup=True):
    from app.services.codeagent_side_effects import SideEffectAdapter
    return SideEffectAdapter(
        key_builder=lambda request, task: "change:C-1:patch:v1",
        lookup=provider.lookup if lookup else None,
    )


def test_business_receipt_replays_success_across_tasks(effect_db):
    db = effect_db
    provider = EffectProvider()
    gateway = ToolPolicyGateway(db=db, mcp_call=provider,
                                side_effect_adapters={"apply_patch": adapter(provider)})
    first = approve_and_execute(db, gateway, effect_request(db))
    second = approve_and_execute(db, gateway, effect_request(db))
    assert first.status == second.status == "succeeded"
    assert first.result == second.result
    assert provider.effects == 1
    assert db.query(CodeAgentToolCall).count() == 2


def test_business_key_argument_conflict_never_sends_another_effect(effect_db):
    db = effect_db
    provider = EffectProvider()
    gateway = ToolPolicyGateway(db=db, mcp_call=provider,
                                side_effect_adapters={"apply_patch": adapter(provider)})
    approve_and_execute(db, gateway, effect_request(db))
    conflict = approve_and_execute(db, gateway, effect_request(db, new_text="different"))
    assert conflict.status == "conflict"
    assert conflict.error_code == "SIDE_EFFECT_KEY_CONFLICT"
    assert provider.effects == 1


def test_unknown_outcome_is_not_resent_even_from_another_task(effect_db):
    db = effect_db
    provider = EffectProvider(lose_response=True)
    gateway = ToolPolicyGateway(db=db, mcp_call=provider,
                                side_effect_adapters={"apply_patch": adapter(provider, lookup=False)})
    first = approve_and_execute(db, gateway, effect_request(db))
    second = approve_and_execute(db, gateway, effect_request(db))
    assert first.status == second.status == "manual_review"
    assert provider.effects == 1
    assert {call.status for call in db.query(CodeAgentToolCall)} == {"outcome_unknown"}
    assert {task.status for task in db.query(CodeAgentTask)} == {"waiting_confirmation"}


@pytest.mark.parametrize("code", [
    "mcp_call_timeout", "mcp_generation_expired", "mcp_call_failed",
    "mcp_unreadable_response",
])
def test_mcp_client_transport_failure_preserves_unknown_outcome(effect_db, code):
    from app.db.models import CodeAgentSideEffectReceipt
    from app.services.codeagent_mcp_client import _failed_result

    db = effect_db
    provider = EffectProvider()

    def uncertain(name, arguments):
        provider.effects += 1
        return _failed_result(name, arguments, "Outcome unavailable", error_code=code)

    gateway = ToolPolicyGateway(db=db, mcp_call=uncertain,
                               side_effect_adapters={"apply_patch": adapter(provider, lookup=False)})
    request = effect_request(db)
    first = approve_and_execute(db, gateway, request)
    replay = gateway.execute(request)
    second = approve_and_execute(db, gateway, effect_request(db))

    assert first.status == replay.status == second.status == "manual_review"
    assert first.error_code == replay.error_code == second.error_code == "SIDE_EFFECT_OUTCOME_UNKNOWN"
    assert {call.status for call in db.query(CodeAgentToolCall)} == {"outcome_unknown"}
    assert db.query(CodeAgentSideEffectReceipt).one().status == "outcome_unknown"
    assert {task.status for task in db.query(CodeAgentTask)} == {"waiting_confirmation"}
    assert provider.effects == 1


def test_lookup_repairs_half_success_without_calling_sender(effect_db):
    from app.services.codeagent_side_effects import reconcile_side_effects
    db = effect_db
    provider = EffectProvider(lose_response=True)
    adapters = {"apply_patch": adapter(provider)}
    gateway = ToolPolicyGateway(db=db, mcp_call=provider, side_effect_adapters=adapters)
    request = effect_request(db)
    assert approve_and_execute(db, gateway, request).status == "manual_review"

    result = reconcile_side_effects(db, adapters=adapters)
    assert result["repaired"] == 1
    assert provider.effects == 1
    assert db.query(CodeAgentToolCall).one().status == "succeeded"
    assert db.query(CodeAgentTask).one().status == "queued"
    assert reconcile_side_effects(db, adapters=adapters)["repaired"] == 0


def test_unsupported_lookup_retains_manual_review_without_resend(effect_db):
    from app.services.codeagent_side_effects import reconcile_side_effects
    db = effect_db
    provider = EffectProvider(lose_response=True)
    adapters = {"apply_patch": adapter(provider, lookup=False)}
    gateway = ToolPolicyGateway(db=db, mcp_call=provider, side_effect_adapters=adapters)
    assert approve_and_execute(db, gateway, effect_request(db)).status == "manual_review"
    assert reconcile_side_effects(db, adapters=adapters)["manual_review"] == 1
    assert db.query(CodeAgentTask).one().status == "waiting_confirmation"
    assert provider.effects == 1


def test_business_receipts_do_not_cross_tenants(effect_db):
    db = effect_db
    provider = EffectProvider()
    gateway = ToolPolicyGateway(db=db, mcp_call=provider,
                                side_effect_adapters={"apply_patch": adapter(provider)})
    approve_and_execute(db, gateway, effect_request(db))
    approve_and_execute(db, gateway, effect_request(db, tenant="tenant-b"))
    assert provider.effects == 2


def test_stale_task_claim_never_dispatches_approved_effect(effect_db):
    db = effect_db
    provider = EffectProvider()
    request = effect_request(db)
    task = db.query(CodeAgentTask).filter_by(id=request.context.task_id).one()
    task.status, task.execution_claim_id = "running", "old-claim"
    db.commit()
    request = replace(request, context=replace(request.context, execution_claim_id="old-claim"))
    gateway = ToolPolicyGateway(db=db, mcp_call=provider,
                               side_effect_adapters={"apply_patch": adapter(provider)})
    assert gateway.execute(request).status == "waiting_confirmation"
    transition_tool_call(db, tenant_id=task.tenant_id, task_id=task.id,
        tool_call_id=request.tool_call_id, expected_status="waiting_confirmation", next_status="approved")
    task.execution_claim_id = "new-claim"
    db.commit()
    stale = gateway.execute(request)
    assert stale.error_code == "EXECUTION_CLAIM_LOST"
    assert provider.effects == 0


@pytest.mark.parametrize("data", [None, "unavailable", [], {"error_code": "mcp_call_timeout"}])
def test_known_failed_command_result_is_recorded_without_uncertainty(effect_db, data):
    db = effect_db
    provider = EffectProvider()
    def failed(name, arguments):
        provider.effects += 1
        return MCPToolResult(name, arguments, "failed", {"exit_code": 1, "error_code": "sandbox_command_failed", "summary": "Command completed unsuccessfully", "data": data})
    gateway = ToolPolicyGateway(db=db, mcp_call=failed, side_effect_adapters={"apply_patch": adapter(provider)})
    result = approve_and_execute(db, gateway, effect_request(db))
    assert result.status == "failed"
    assert db.query(CodeAgentToolCall).one().status == "failed"


@pytest.mark.parametrize("data", [
    None, "unavailable", [], {},
    {"error_code": "sandbox_patch_conflict"}, {"error_code": "MCP_INVALID_ARGUMENTS"},
])
def test_non_transport_failure_data_does_not_require_manual_review(effect_db, data):
    from app.db.models import CodeAgentSideEffectReceipt

    db = effect_db
    provider = EffectProvider()

    def failed(name, arguments):
        return MCPToolResult(name, arguments, "failed", {"summary": "Rejected", "data": data})

    gateway = ToolPolicyGateway(db=db, mcp_call=failed,
                               side_effect_adapters={"apply_patch": adapter(provider)})
    assert approve_and_execute(db, gateway, effect_request(db)).status == "failed"
    assert db.query(CodeAgentToolCall).one().status == "failed"
    assert db.query(CodeAgentSideEffectReceipt).one().status == "failed"


@pytest.mark.parametrize("code", ["sandbox_transport_failed", "sandbox_timeout", "sandbox_execution_failed", "sandbox_output_limit"])
def test_post_dispatch_sandbox_failures_are_unknown(effect_db, code):
    db = effect_db
    provider = EffectProvider()
    def uncertain(name, arguments):
        provider.effects += 1
        return MCPToolResult(name, arguments, "failed", {"error_code": code, "summary": "Outcome unavailable"})
    gateway = ToolPolicyGateway(db=db, mcp_call=uncertain, side_effect_adapters={"apply_patch": adapter(provider)})
    assert approve_and_execute(db, gateway, effect_request(db)).status == "manual_review"
    assert db.query(CodeAgentTask).one().status == "waiting_confirmation"
    assert provider.effects == 1


@pytest.mark.parametrize("malformation", ["wrong_tool", "invalid_result"])
def test_malformed_effect_response_is_uncertain_and_never_resent(effect_db, malformation):
    db = effect_db
    provider = EffectProvider()
    def malformed(name, arguments):
        provider.effects += 1
        return MCPToolResult("wrong_tool" if malformation == "wrong_tool" else name,
                             arguments, "success", {} if malformation == "wrong_tool" else None)
    gateway = ToolPolicyGateway(db=db, mcp_call=malformed, side_effect_adapters={"apply_patch": adapter(provider)})
    request = effect_request(db)
    assert approve_and_execute(db, gateway, request).status == "manual_review"
    assert gateway.execute(request).status == "manual_review"
    assert provider.effects == 1


def test_mcp_dispatch_releases_the_database_transaction(effect_db):
    provider = EffectProvider()
    transaction_states = []

    def send(name, arguments):
        transaction_states.append(effect_db.in_transaction())
        return provider(name, arguments)

    gateway = ToolPolicyGateway(db=effect_db, mcp_call=send,
                                side_effect_adapters={"apply_patch": adapter(provider)})
    result = approve_and_execute(effect_db, gateway, effect_request(effect_db))
    assert result.status == "succeeded"
    assert transaction_states == [False]


def test_server_adapter_receives_business_key_outside_database_transaction(effect_db):
    from app.services.codeagent_side_effects import SideEffectAdapter
    db = effect_db
    received = []
    def send(name, arguments, context, key):
        assert not db.in_transaction()
        received.append((context.tenant_id, key))
        return MCPToolResult(name, arguments, "success", {"summary": "Business effect committed"})
    policy = SideEffectAdapter(key_builder=lambda request, task: "change:C-1:patch:v1", send=send)
    gateway = ToolPolicyGateway(db=db, mcp_call=lambda *args: pytest.fail("Adapter was bypassed"),
                               side_effect_adapters={"apply_patch": policy})
    assert approve_and_execute(db, gateway, effect_request(db)).status == "succeeded"
    assert received == [("tenant-a", "change:C-1:patch:v1")]


@pytest.mark.parametrize("lose_response", [False, True])
def test_late_effect_result_does_not_change_replacement_task_owner(effect_db, lose_response):
    from app.db.models import CodeAgentSideEffectReceipt
    db = effect_db
    request = effect_request(db)
    task = db.query(CodeAgentTask).filter_by(id=request.context.task_id).one()
    task.status, task.execution_claim_id = "running", "old-owner"
    db.commit()
    request = replace(request, context=replace(request.context, execution_claim_id="old-owner"))
    provider = EffectProvider(lose_response=lose_response)
    def late(name, arguments):
        # 模拟工具执行权持久化后、响应返回前发生任务接管。
        current = db.query(CodeAgentTask).filter_by(id=request.context.task_id).one()
        current.execution_claim_id = "replacement-owner"
        db.commit()
        return provider(name, arguments)
    gateway = ToolPolicyGateway(db=db, mcp_call=late, side_effect_adapters={"apply_patch": adapter(provider)})
    assert gateway.execute(request).status == "waiting_confirmation"
    transition_tool_call(db, tenant_id=task.tenant_id, task_id=task.id,
        tool_call_id=request.tool_call_id, expected_status="waiting_confirmation", next_status="approved")
    result = gateway.execute(replace(request, on_observation=lambda value: pytest.fail("Stale owner advanced runtime")))
    assert result.error_code == "EXECUTION_CLAIM_LOST"
    db.refresh(task)
    assert (task.status, task.execution_claim_id) == ("running", "replacement-owner")
    assert db.query(CodeAgentSideEffectReceipt).one().status == ("outcome_unknown" if lose_response else "succeeded")
    assert provider.effects == 1


def test_interrupted_effect_intent_is_parked_without_resending(effect_db):
    db = effect_db
    request = effect_request(db)
    task = db.query(CodeAgentTask).filter_by(id=request.context.task_id).one()
    task.status, task.execution_claim_id = "running", "old-owner"
    db.commit()
    request = replace(request, context=replace(request.context, execution_claim_id="old-owner"))
    provider = EffectProvider()
    def crash(name, arguments):
        provider(name, arguments)
        raise SystemExit("worker terminated after provider commit")
    gateway = ToolPolicyGateway(db=db, mcp_call=crash, side_effect_adapters={"apply_patch": adapter(provider)})
    with pytest.raises(SystemExit):
        approve_and_execute(db, gateway, request)
    db.rollback()
    task.execution_claim_id = "replacement-owner"
    db.commit()
    request = replace(request, context=replace(request.context, execution_claim_id="replacement-owner"))
    recovered = gateway.execute(request)
    assert recovered.status == "manual_review"
    assert db.query(CodeAgentTask).one().status == "waiting_confirmation"
    assert provider.effects == 1


@pytest.mark.parametrize("provider_success", [True, False])
@pytest.mark.parametrize("replacement_observed", [False, True])
@pytest.mark.parametrize("cross_task_waiter", [False, True])
def test_late_provider_fact_reconciles_parked_task_without_resend(effect_db, provider_success, replacement_observed, cross_task_waiter):
    from app.db.models import CodeAgentSideEffectReceipt, CodeAgentTaskDispatchOutbox
    from app.services.codeagent_side_effects import reconcile_side_effects
    db = effect_db
    request = effect_request(db)
    task = db.query(CodeAgentTask).filter_by(id=request.context.task_id).one()
    task.status, task.execution_claim_id = "running", "old-owner"
    db.commit()
    request = replace(request, context=replace(request.context, execution_claim_id="old-owner"))
    provider = EffectProvider()
    adapters = {"apply_patch": adapter(provider, lookup=False)}
    def late(name, arguments):
        provider.effects += 1
        if cross_task_waiter:
            other = effect_request(db)
            other_gateway = ToolPolicyGateway(db=db, mcp_call=lambda *args: pytest.fail("Effect resent"), side_effect_adapters=adapters)
            assert approve_and_execute(db, other_gateway, other).status == "manual_review"
        if replacement_observed:
            current = db.query(CodeAgentTask).filter_by(id=request.context.task_id).one()
            current.execution_claim_id = "replacement-owner"
            db.commit()
            successor = replace(request, context=replace(request.context, execution_claim_id="replacement-owner"))
            assert ToolPolicyGateway(db=db, mcp_call=lambda *args: pytest.fail("Effect resent"),
                side_effect_adapters=adapters).execute(successor).status == "manual_review"
        else:
            assert reconcile_side_effects(db, adapters=adapters, stale_seconds=0)["manual_review"] == 1
        return MCPToolResult(name, arguments, "success" if provider_success else "failed",
            {"summary": "Confirmed outcome", "error_code": None if provider_success else "sandbox_command_failed"})
    gateway = ToolPolicyGateway(db=db, mcp_call=late, side_effect_adapters=adapters)
    result = approve_and_execute(db, gateway, request)
    assert result.error_code == "EXECUTION_CLAIM_LOST"
    assert db.query(CodeAgentSideEffectReceipt).one().status == ("succeeded" if provider_success else "failed")
    assert reconcile_side_effects(db, adapters=adapters)["repaired"] == 1
    db.refresh(task)
    assert task.status == "queued"
    assert db.query(CodeAgentTaskDispatchOutbox).filter_by(task_id=task.id, status="pending").count() == 1
    assert db.query(CodeAgentTask).filter_by(status="queued").count() == (2 if cross_task_waiter else 1)
    assert db.query(CodeAgentTaskDispatchOutbox).filter_by(status="pending").count() == (2 if cross_task_waiter else 1)
    assert provider.effects == 1
