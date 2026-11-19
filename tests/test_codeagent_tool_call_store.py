from __future__ import annotations

from dataclasses import replace

import pytest

from app.core.retry import ExponentialBackoff
from app.db.models import ChatSession, CodeAgentTask, CodeAgentTaskCheckpoint, CodeAgentToolCall
from app.services.codeagent_tool_call_store import (
    ToolCallConflict,
    ToolCallCreateRequest,
    ToolCallStateConflict,
    create_or_get_tool_call,
    save_task_checkpoint,
    transition_tool_call,
)
from app.services import codeagent_tool_call_store as tool_call_store_module


def _make_task(db, *, tenant_id: str = "tenant-a", requested_by: str = "alice") -> CodeAgentTask:
    session = ChatSession(owner_username=requested_by, tenant_id=tenant_id)
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by=requested_by,
        topic="排查日志",
        tenant_id=tenant_id,
        permission_tags=["public"],
        runtime_version="planner-executor-v1",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _request(task: CodeAgentTask, *, tool_call_id: str = "call-1") -> ToolCallCreateRequest:
    return ToolCallCreateRequest(
        tenant_id=task.tenant_id,
        task_id=task.id,
        session_id=task.session_id,
        tool_call_id=tool_call_id,
        requested_by=task.requested_by,
        agent_name="debugger",
        tool_name="log_query",
        permission_tags=list(task.permission_tags),
        normalized_arguments={"trace_id": "trace-1"},
        policy_version="rbac-v1",
        permission_action="ask",
    )


def test_tool_call_is_unique_by_tenant_task_and_call_id(postgres_test_session) -> None:
    db = postgres_test_session
    task = _make_task(db)

    first, created = create_or_get_tool_call(db, _request(task), "hash-a")
    second, created_again = create_or_get_tool_call(db, _request(task), "hash-a")

    assert created is True
    assert created_again is False
    assert second.id == first.id
    assert db.query(CodeAgentToolCall).count() == 1


def test_same_call_id_with_different_arguments_is_rejected(postgres_test_session) -> None:
    db = postgres_test_session
    task = _make_task(db)
    create_or_get_tool_call(db, _request(task), "hash-a")

    with pytest.raises(ToolCallConflict):
        create_or_get_tool_call(db, _request(task), "hash-b")


def test_existing_tool_call_still_requires_the_persisted_task_boundary(postgres_test_session) -> None:
    db = postgres_test_session
    task = _make_task(db)
    request = _request(task)
    create_or_get_tool_call(db, request, "hash-a")

    with pytest.raises(ToolCallConflict):
        create_or_get_tool_call(
            db,
            replace(request, requested_by="mallory"),
            "hash-a",
        )


def test_same_public_call_id_is_isolated_by_tenant_and_task(postgres_test_session) -> None:
    db = postgres_test_session
    first_task = _make_task(db, tenant_id="tenant-a", requested_by="alice")
    second_task = _make_task(db, tenant_id="tenant-b", requested_by="bob")

    first, _ = create_or_get_tool_call(db, _request(first_task), "hash-a")
    second, _ = create_or_get_tool_call(db, _request(second_task), "hash-b")

    assert first.id != second.id
    assert db.query(CodeAgentToolCall).count() == 2


def test_transition_uses_compare_and_swap_and_full_tenant_identity(postgres_test_session) -> None:
    db = postgres_test_session
    first_task = _make_task(db, tenant_id="tenant-a", requested_by="alice")
    second_task = _make_task(db, tenant_id="tenant-b", requested_by="bob")
    first, _ = create_or_get_tool_call(db, _request(first_task), "hash-a")
    second, _ = create_or_get_tool_call(db, _request(second_task), "hash-b")

    updated = transition_tool_call(
        db,
        tenant_id=first_task.tenant_id,
        task_id=first_task.id,
        tool_call_id=first.tool_call_id,
        expected_status="received",
        next_status="waiting_confirmation",
        confirmation_token_hash="token-hash",
    )

    db.refresh(second)
    assert updated.status == "waiting_confirmation"
    assert updated.confirmation_token_hash == "token-hash"
    assert second.status == "received"
    with pytest.raises(ToolCallStateConflict):
        transition_tool_call(
            db,
            tenant_id=first_task.tenant_id,
            task_id=first_task.id,
            tool_call_id=first.tool_call_id,
            expected_status="received",
            next_status="approved",
        )


def test_repeated_tool_transition_to_the_same_target_is_idempotent(postgres_test_session) -> None:
    db = postgres_test_session
    task = _make_task(db)
    call, _ = create_or_get_tool_call(db, _request(task), "hash-a")

    first = transition_tool_call(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call_id=call.tool_call_id,
        expected_status="received",
        next_status="executing",
        execution_claim_id="claim-a",
    )
    repeated = transition_tool_call(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call_id=call.tool_call_id,
        expected_status="received",
        next_status="executing",
        execution_claim_id="claim-a",
    )

    assert first.status == "executing"
    assert repeated.status == "executing"
    assert repeated.execution_claim_id == "claim-a"

    with pytest.raises(ToolCallStateConflict) as exc_info:
        transition_tool_call(
            db,
            tenant_id=task.tenant_id,
            task_id=task.id,
            tool_call_id=call.tool_call_id,
            expected_status="received",
            next_status="executing",
            execution_claim_id="claim-b",
            retry_policy=ExponentialBackoff(0.01, 1.0, 2.0, 0.0, lambda: 0.0),
            max_attempts=3,
            sleep=pytest.fail,
        )

    assert exc_info.value.attempts == 1
    db.expire_all()
    assert db.query(CodeAgentToolCall).filter_by(id=call.id).one().execution_claim_id == "claim-a"


@pytest.mark.parametrize(
    "execution_claim_id",
    [None, "", "   ", 42, "x" * 65],
)
def test_executing_transition_requires_a_valid_execution_claim(
    postgres_test_session,
    execution_claim_id: object,
) -> None:
    db = postgres_test_session
    task = _make_task(db)
    call, _ = create_or_get_tool_call(db, _request(task), "hash-a")

    fields = (
        {}
        if execution_claim_id is None
        else {"execution_claim_id": execution_claim_id}
    )
    with pytest.raises(ValueError, match="execution_claim_id"):
        transition_tool_call(
            db,
            tenant_id=task.tenant_id,
            task_id=task.id,
            tool_call_id=call.tool_call_id,
            expected_status="received",
            next_status="executing",
            **fields,
        )

    db.expire_all()
    persisted = db.query(CodeAgentToolCall).filter_by(id=call.id).one()
    assert persisted.status == "received"


def test_terminal_incompatible_tool_transition_does_not_retry(postgres_test_session) -> None:
    db = postgres_test_session
    task = _make_task(db)
    call, _ = create_or_get_tool_call(db, _request(task), "hash-a")
    transition_tool_call(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call_id=call.tool_call_id,
        expected_status="received",
        next_status="failed",
    )

    with pytest.raises(ToolCallStateConflict):
        transition_tool_call(
            db,
            tenant_id=task.tenant_id,
            task_id=task.id,
            tool_call_id=call.tool_call_id,
            expected_status="received",
            next_status="executing",
            execution_claim_id="claim-a",
            retry_policy=ExponentialBackoff(0.01, 1.0, 2.0, 0.0, lambda: 0.0),
            max_attempts=3,
            sleep=pytest.fail,
        )


def test_only_the_execution_claim_owner_can_finalize_a_tool_call(postgres_test_session) -> None:
    db = postgres_test_session
    task = _make_task(db)
    call, _ = create_or_get_tool_call(db, _request(task), "hash-a")
    transition_tool_call(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call_id=call.tool_call_id,
        expected_status="received",
        next_status="executing",
        execution_claim_id="claim-a",
    )

    with pytest.raises(ToolCallStateConflict):
        transition_tool_call(
            db,
            tenant_id=task.tenant_id,
            task_id=task.id,
            tool_call_id=call.tool_call_id,
            expected_status="executing",
            expected_claim_id="claim-b",
            next_status="succeeded",
            execution_claim_id="claim-b",
            result_summary={"summary": "wrong owner"},
            retry_policy=ExponentialBackoff(0.01, 1.0, 2.0, 0.0, lambda: 0.0),
            max_attempts=3,
            sleep=pytest.fail,
        )

    persisted = db.query(CodeAgentToolCall).filter_by(id=call.id).one()
    assert persisted.status == "executing"
    assert persisted.execution_claim_id == "claim-a"


def test_executing_transition_rejects_an_omitted_owner_claim(postgres_test_session) -> None:
    db = postgres_test_session
    task = _make_task(db)
    call, _ = create_or_get_tool_call(db, _request(task), "hash-a")
    transition_tool_call(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call_id=call.tool_call_id,
        expected_status="received",
        next_status="executing",
        execution_claim_id="claim-a",
    )

    with pytest.raises(ValueError, match="expected_claim_id"):
        transition_tool_call(
            db,
            tenant_id=task.tenant_id,
            task_id=task.id,
            tool_call_id=call.tool_call_id,
            expected_status="executing",
            next_status="succeeded",
            execution_claim_id="claim-a",
            result_summary={"summary": "unowned result"},
        )

    db.expire_all()
    persisted = db.query(CodeAgentToolCall).filter_by(id=call.id).one()
    assert persisted.status == "executing"
    assert persisted.result_summary == {}


def test_explicit_null_claim_constraint_blocks_a_claimed_tool_call(postgres_test_session) -> None:
    db = postgres_test_session
    task = _make_task(db)
    call, _ = create_or_get_tool_call(db, _request(task), "hash-a")
    transition_tool_call(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call_id=call.tool_call_id,
        expected_status="received",
        next_status="waiting_confirmation",
        execution_claim_id="claim-a",
    )

    with pytest.raises(ToolCallStateConflict):
        transition_tool_call(
            db,
            tenant_id=task.tenant_id,
            task_id=task.id,
            tool_call_id=call.tool_call_id,
            expected_status="waiting_confirmation",
            expected_claim_id=None,
            next_status="approved",
            confirmation_token_hash=None,
            max_attempts=1,
        )

    db.expire_all()
    persisted = db.query(CodeAgentToolCall).filter_by(id=call.id).one()
    assert persisted.status == "waiting_confirmation"
    assert persisted.execution_claim_id == "claim-a"


def test_tool_transition_retries_a_transient_zero_row_update(
    postgres_test_session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = postgres_test_session
    task = _make_task(db)
    call, _ = create_or_get_tool_call(db, _request(task), "hash-a")
    real_update = tool_call_store_module._conditional_tool_call_update
    attempts = 0
    delays: list[float] = []

    def conflict_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return 0
        return real_update(*args, **kwargs)

    monkeypatch.setattr(
        tool_call_store_module,
        "_conditional_tool_call_update",
        conflict_once,
    )

    updated = transition_tool_call(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call_id=call.tool_call_id,
        expected_status="received",
        next_status="executing",
        execution_claim_id="claim-a",
        retry_policy=ExponentialBackoff(0.01, 1.0, 2.0, 0.0, lambda: 0.0),
        max_attempts=2,
        sleep=delays.append,
    )

    assert updated.status == "executing"
    assert attempts == 2
    assert delays == [0.01]


def test_checkpoint_copies_task_boundary_and_is_unique_by_version(postgres_test_session) -> None:
    db = postgres_test_session
    task = _make_task(db)
    tool_call, _ = create_or_get_tool_call(db, _request(task), "hash-a")

    checkpoint = save_task_checkpoint(
        db,
        task_id=task.id,
        checkpoint_version=1,
        state={"status": "waiting_confirmation", "step": 2},
        pending_tool_call_id=tool_call.id,
    )

    assert isinstance(checkpoint, CodeAgentTaskCheckpoint)
    assert checkpoint.tenant_id == task.tenant_id
    assert checkpoint.permission_tags == task.permission_tags
    assert checkpoint.pending_tool_call_id == tool_call.id
    assert checkpoint.state["step"] == 2
    assert db.query(CodeAgentTaskCheckpoint).count() == 1
