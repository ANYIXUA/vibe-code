from __future__ import annotations

from dataclasses import dataclass
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    TOOL_CALL_STATUSES,
    CodeAgentTask,
    CodeAgentTaskCheckpoint,
    CodeAgentToolCall,
)


class ToolCallConflict(RuntimeError):
    pass


class ToolCallStateConflict(RuntimeError):
    pass


@dataclass(frozen=True)
class ToolCallCreateRequest:
    tenant_id: str
    task_id: str
    session_id: str
    tool_call_id: str
    requested_by: str
    agent_name: str
    tool_name: str
    permission_tags: list[str]
    normalized_arguments: dict[str, object]
    policy_version: str
    permission_action: str


_TRANSITION_FIELDS = {
    "permission_action",
    "confirmation_token_hash",
    "confirmation_expires_at",
    "result_summary",
    "error_message",
}


def _query_tool_call(db: Session, request: ToolCallCreateRequest):
    return db.query(CodeAgentToolCall).filter(
        CodeAgentToolCall.tenant_id == request.tenant_id,
        CodeAgentToolCall.task_id == request.task_id,
        CodeAgentToolCall.tool_call_id == request.tool_call_id,
    )


def _return_existing_or_raise(
    existing: CodeAgentToolCall,
    request: ToolCallCreateRequest,
    arguments_hash: str,
) -> tuple[CodeAgentToolCall, bool]:
    if existing.arguments_hash != arguments_hash:
        raise ToolCallConflict(
            f"Tool call {existing.tool_call_id} was already received with different arguments."
        )
    if existing.policy_version != request.policy_version:
        raise ToolCallConflict(
            f"Tool call {existing.tool_call_id} was already decided under a different policy version."
        )
    if existing.tool_name != request.tool_name or existing.agent_name != request.agent_name:
        raise ToolCallConflict(
            f"Tool call {existing.tool_call_id} cannot be rebound to another tool or agent."
        )
    if existing.permission_action != request.permission_action:
        raise ToolCallConflict(
            f"Tool call {existing.tool_call_id} permission action changed since the first decision."
        )
    return existing, False


def _validate_request_boundary(db: Session, request: ToolCallCreateRequest) -> None:
    task = (
        db.query(CodeAgentTask)
        .filter(
            CodeAgentTask.id == request.task_id,
            CodeAgentTask.tenant_id == request.tenant_id,
        )
        .one_or_none()
    )
    if task is None:
        raise ToolCallConflict("Tool call tenant/task boundary does not match a persisted task.")
    if task.session_id != request.session_id or task.requested_by != request.requested_by:
        raise ToolCallConflict("Tool call ownership boundary does not match the persisted task.")
    if set(task.permission_tags or []) != set(request.permission_tags):
        raise ToolCallConflict("Tool call permission tags do not match the persisted task.")


def create_or_get_tool_call(
    db: Session,
    request: ToolCallCreateRequest,
    arguments_hash: str,
    *,
    commit: bool = True,
) -> tuple[CodeAgentToolCall, bool]:
    _validate_request_boundary(db, request)
    existing = _query_tool_call(db, request).one_or_none()
    if existing is not None:
        return _return_existing_or_raise(existing, request, arguments_hash)

    tool_call = CodeAgentToolCall(
        tenant_id=request.tenant_id,
        task_id=request.task_id,
        session_id=request.session_id,
        tool_call_id=request.tool_call_id,
        requested_by=request.requested_by,
        agent_name=request.agent_name,
        tool_name=request.tool_name,
        permission_tags=list(request.permission_tags),
        status="received",
        arguments_hash=arguments_hash,
        normalized_arguments=dict(request.normalized_arguments),
        policy_version=request.policy_version,
        permission_action=request.permission_action,
    )
    db.add(tool_call)
    try:
        if commit:
            db.commit()
        else:
            db.flush()
    except IntegrityError:
        db.rollback()
        existing = _query_tool_call(db, request).one_or_none()
        if existing is None:
            raise
        return _return_existing_or_raise(existing, request, arguments_hash)
    db.refresh(tool_call)
    return tool_call, True


def transition_tool_call(
    db: Session,
    *,
    tenant_id: str,
    task_id: str,
    tool_call_id: str,
    expected_status: str,
    next_status: str,
    commit: bool = True,
    **fields: object,
) -> CodeAgentToolCall:
    if next_status not in TOOL_CALL_STATUSES:
        raise ValueError(f"Unsupported tool call status: {next_status}")
    unsupported_fields = sorted(set(fields) - _TRANSITION_FIELDS)
    if unsupported_fields:
        raise ValueError(f"Unsupported tool call transition fields: {', '.join(unsupported_fields)}")

    updated = (
        db.query(CodeAgentToolCall)
        .filter(
            CodeAgentToolCall.tenant_id == tenant_id,
            CodeAgentToolCall.task_id == task_id,
            CodeAgentToolCall.tool_call_id == tool_call_id,
            CodeAgentToolCall.status == expected_status,
        )
        .update({"status": next_status, **fields}, synchronize_session="fetch")
    )
    if updated != 1:
        db.rollback()
        raise ToolCallStateConflict(
            f"Tool call state changed before transition: {tenant_id}/{task_id}/{tool_call_id}"
        )
    if commit:
        db.commit()
    else:
        db.flush()
    return (
        db.query(CodeAgentToolCall)
        .filter(
            CodeAgentToolCall.tenant_id == tenant_id,
            CodeAgentToolCall.task_id == task_id,
            CodeAgentToolCall.tool_call_id == tool_call_id,
        )
        .one()
    )


def save_task_checkpoint(
    db: Session,
    task_id: str,
    checkpoint_version: int,
    state: dict[str, object],
    pending_tool_call_id: str | None,
    *,
    commit: bool = True,
) -> CodeAgentTaskCheckpoint:
    task = db.query(CodeAgentTask).filter(CodeAgentTask.id == task_id).one()
    if pending_tool_call_id is not None:
        pending_call = (
            db.query(CodeAgentToolCall)
            .filter(
                CodeAgentToolCall.id == pending_tool_call_id,
                CodeAgentToolCall.task_id == task.id,
                CodeAgentToolCall.tenant_id == task.tenant_id,
            )
            .one_or_none()
        )
        if pending_call is None:
            raise ToolCallConflict("Pending tool call does not belong to the checkpoint task.")
    checkpoint = CodeAgentTaskCheckpoint(
        tenant_id=task.tenant_id,
        permission_tags=list(task.permission_tags or []),
        task_id=task.id,
        checkpoint_version=checkpoint_version,
        state=dict(state),
        pending_tool_call_id=pending_tool_call_id,
    )
    db.add(checkpoint)
    if commit:
        db.commit()
        db.refresh(checkpoint)
    else:
        db.flush()
    return checkpoint


def get_latest_task_checkpoint(db: Session, task_id: str) -> CodeAgentTaskCheckpoint | None:
    return (
        db.query(CodeAgentTaskCheckpoint)
        .filter(CodeAgentTaskCheckpoint.task_id == task_id)
        .order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc())
        .first()
    )
