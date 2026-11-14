from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.retry import ExponentialBackoff
from app.core.runtime import RuntimeContextNotBound, get_runtime
from app.db.models import (
    TOOL_CALL_STATUSES,
    CodeAgentTask,
    CodeAgentTaskCheckpoint,
    CodeAgentToolCall,
)


logger = logging.getLogger(__name__)
TOOL_CALL_TERMINAL_STATUSES = frozenset(
    {"denied", "succeeded", "failed", "canceled"}
)


class ToolCallConflict(RuntimeError):
    pass


class ToolCallStateConflict(RuntimeError):
    # 保存冲突的租户、任务、调用及尝试次数，便于上层识别状态竞争。
    def __init__(
        self,
        tenant_id: str,
        task_id: str,
        tool_call_id: str,
        *,
        attempts: int,
        current_status: str | None = None,
    ) -> None:
        super().__init__(
            f"Tool call state conflict: {tenant_id}/{task_id}/{tool_call_id}"
        )
        self.tenant_id = tenant_id
        self.task_id = task_id
        self.tool_call_id = tool_call_id
        self.attempts = attempts
        self.current_status = current_status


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
    "archived_result",
    "observation_status",
    "observation_error_code",
    "result_trust",
    "error_message",
    "execution_claim_id",
    "side_effect_key",
    "task_execution_claim_id",
}
_TOOL_EXCLUSIVE_CLAIM_TARGETS = {"executing": "execution_claim_id"}
_EXPECTED_TOOL_CLAIM_UNSET = object()


# 进入 executing 前必须提供有效执行认领，确保执行所有权可追踪。
def _validate_exclusive_tool_claim(
    next_status: str,
    fields: Mapping[str, object],
) -> None:
    if next_status not in _TOOL_EXCLUSIVE_CLAIM_TARGETS:
        return
    claim_id = fields.get("execution_claim_id")
    if (
        not isinstance(claim_id, str)
        or not claim_id.strip()
        or len(claim_id) > 64
    ):
        raise ValueError(
            "execution_claim_id must be a non-empty string of at most 64 characters "
            f"when transitioning to {next_status}"
        )


# 从 executing 状态迁移时必须明确旧执行认领，阻止其他执行者回写。
def _validate_expected_tool_claim(
    expected_status: str,
    expected_claim_id: object,
) -> None:
    if expected_claim_id is _EXPECTED_TOOL_CLAIM_UNSET:
        if expected_status == "executing":
            raise ValueError(
                "expected_claim_id must be provided when transitioning from executing"
            )
        return
    if expected_claim_id is None:
        if expected_status == "executing":
            raise ValueError(
                "expected_claim_id must be a non-empty execution owner claim "
                "when transitioning from executing"
            )
        return
    if (
        not isinstance(expected_claim_id, str)
        or not expected_claim_id.strip()
        or len(expected_claim_id) > 64
    ):
        raise ValueError(
            "expected_claim_id must be a non-empty string of at most 64 characters"
        )


# 从运行时读取状态迁移退避策略，未绑定运行时时使用单次无等待尝试。
def _default_transition_retry() -> tuple[ExponentialBackoff, int]:
    try:
        settings = get_runtime().settings
    except RuntimeContextNotBound:
        return ExponentialBackoff(0.0, 0.0, 2.0, 0.0, lambda: 0.0), 1
    return (
        ExponentialBackoff(
            settings.state_transition_backoff_initial_seconds,
            settings.state_transition_backoff_max_seconds,
            settings.state_transition_backoff_multiplier,
            settings.state_transition_backoff_jitter_ratio,
            random.random,
        ),
        settings.state_transition_max_attempts,
    )


# 失效 ORM 缓存后按租户、任务与调用标识读取最新账本状态。
def _load_tool_call_fresh(
    db: Session,
    *,
    tenant_id: str,
    task_id: str,
    tool_call_id: str,
) -> CodeAgentToolCall | None:
    db.expire_all()
    return (
        db.query(CodeAgentToolCall)
        .filter(
            CodeAgentToolCall.tenant_id == tenant_id,
            CodeAgentToolCall.task_id == task_id,
            CodeAgentToolCall.tool_call_id == tool_call_id,
        )
        .one_or_none()
    )


# 核对目标字段是否已落库，用于识别同一迁移的幂等重放。
def _tool_transition_values_match(
    tool_call: CodeAgentToolCall,
    fields: Mapping[str, object],
) -> bool:
    return all(getattr(tool_call, name) == expected for name, expected in fields.items())


# 以原状态和可选执行认领作为条件，原子更新工具调用状态及允许字段。
def _conditional_tool_call_update(
    db: Session,
    *,
    tenant_id: str,
    task_id: str,
    tool_call_id: str,
    expected_status: str,
    expected_claim_id: object,
    next_status: str,
    fields: Mapping[str, object],
) -> int:
    query = db.query(CodeAgentToolCall).filter(
        CodeAgentToolCall.tenant_id == tenant_id,
        CodeAgentToolCall.task_id == task_id,
        CodeAgentToolCall.tool_call_id == tool_call_id,
        CodeAgentToolCall.status == expected_status,
    )
    if expected_claim_id is not _EXPECTED_TOOL_CLAIM_UNSET:
        query = query.filter(CodeAgentToolCall.execution_claim_id == expected_claim_id)
    return int(query.update({"status": next_status, **fields}, synchronize_session=False))


# 构造严格限定租户、任务和调用标识的账本查询。
def _query_tool_call(db: Session, request: ToolCallCreateRequest):
    return db.query(CodeAgentToolCall).filter(
        CodeAgentToolCall.tenant_id == request.tenant_id,
        CodeAgentToolCall.task_id == request.task_id,
        CodeAgentToolCall.tool_call_id == request.tool_call_id,
    )


# 仅在参数、策略、工具、Agent 和权限动作均一致时复用旧调用。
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


# 将新工具调用的归属和权限标签与持久化任务核对，防止跨边界写入。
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


# 按调用标识幂等创建账本，并在唯一约束竞争后重新核验已有记录。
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


# 用条件更新推进工具状态，区分幂等重放、不可兼容冲突和可退避重试。
def transition_tool_call(
    db: Session,
    *,
    tenant_id: str,
    task_id: str,
    tool_call_id: str,
    expected_status: str,
    next_status: str,
    expected_claim_id: object = _EXPECTED_TOOL_CLAIM_UNSET,
    commit: bool = True,
    retry_policy: ExponentialBackoff | None = None,
    sleep: Callable[[float], object] = time.sleep,
    max_attempts: int | None = None,
    **fields: object,
) -> CodeAgentToolCall:
    if next_status not in TOOL_CALL_STATUSES:
        raise ValueError(f"Unsupported tool call status: {next_status}")
    unsupported_fields = sorted(set(fields) - _TRANSITION_FIELDS)
    if unsupported_fields:
        raise ValueError(f"Unsupported tool call transition fields: {', '.join(unsupported_fields)}")
    _validate_exclusive_tool_claim(next_status, fields)
    _validate_expected_tool_claim(expected_status, expected_claim_id)
    default_policy, default_attempts = _default_transition_retry()
    active_policy = retry_policy or default_policy
    attempt_limit = default_attempts if max_attempts is None else max_attempts
    if attempt_limit < 1:
        raise ValueError("max_attempts must be at least 1")

    for attempt in range(1, attempt_limit + 1):
        # 状态与执行认领一并作为比较条件，防止旧执行者覆盖接管后的调用。
        updated = _conditional_tool_call_update(
            db,
            tenant_id=tenant_id,
            task_id=task_id,
            tool_call_id=tool_call_id,
            expected_status=expected_status,
            expected_claim_id=expected_claim_id,
            next_status=next_status,
            fields=fields,
        )
        if updated == 1:
            if commit:
                db.commit()
            tool_call = _load_tool_call_fresh(
                db,
                tenant_id=tenant_id,
                task_id=task_id,
                tool_call_id=tool_call_id,
            )
            if tool_call is None:
                db.rollback()
                raise ToolCallStateConflict(
                    tenant_id,
                    task_id,
                    tool_call_id,
                    attempts=attempt,
                )
            if attempt > 1:
                logger.info(
                    "Tool call state transition succeeded after retry",
                    extra={
                        "event": "tool_call_state_transition_retried",
                        "component": "tool_call_store",
                        "task_id": task_id,
                        "attempt": attempt,
                        "retry_delay_ms": 0,
                    },
                )
            return tool_call

        db.rollback()
        current = _load_tool_call_fresh(
            db,
            tenant_id=tenant_id,
            task_id=task_id,
            tool_call_id=tool_call_id,
        )
        current_status = None if current is None else str(current.status)
        exclusive_claim_field = _TOOL_EXCLUSIVE_CLAIM_TARGETS.get(next_status)
        ownership_matches = (
            expected_claim_id is _EXPECTED_TOOL_CLAIM_UNSET
            or (
                current is not None
                and current.execution_claim_id == expected_claim_id
            )
        )
        if current is not None and current_status == next_status:
            claim_matches = True
            if exclusive_claim_field is not None:
                requested_claim = str(fields.get(exclusive_claim_field) or "")
                persisted_claim = str(getattr(current, exclusive_claim_field) or "")
                claim_matches = bool(requested_claim) and requested_claim == persisted_claim
            if (
                ownership_matches
                and claim_matches
                and _tool_transition_values_match(current, fields)
            ):
                return current
        incompatible = (
            current is None
            or current_status in TOOL_CALL_TERMINAL_STATUSES
            or current_status != expected_status
            or not ownership_matches
            or (exclusive_claim_field is not None and current_status == next_status)
        )
        if incompatible or attempt >= attempt_limit:
            logger.warning(
                "Tool call state transition conflict",
                extra={
                    "event": "tool_call_state_transition_exhausted",
                    "component": "tool_call_store",
                    "task_id": task_id,
                    "attempt": attempt,
                    "retry_delay_ms": 0,
                    "error_code": "TOOL_CALL_STATE_CONFLICT",
                },
            )
            raise ToolCallStateConflict(
                tenant_id,
                task_id,
                tool_call_id,
                attempts=attempt,
                current_status=current_status,
            )

        delay = active_policy.delay_for_attempt(attempt)
        logger.warning(
            "Retrying tool call state transition",
            extra={
                "event": "tool_call_state_transition_conflict",
                "component": "tool_call_store",
                "task_id": task_id,
                "attempt": attempt,
                "retry_delay_ms": round(delay * 1000),
                "error_code": "TOOL_CALL_STATE_CONFLICT",
            },
        )
        sleep(delay)

    raise AssertionError("unreachable")


# 验证待确认调用属于同一任务，再保存带租户和权限标签的检查点。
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


# 按递减版本读取任务最新检查点，供恢复流程继续执行。
def get_latest_task_checkpoint(db: Session, task_id: str) -> CodeAgentTaskCheckpoint | None:
    return (
        db.query(CodeAgentTaskCheckpoint)
        .filter(CodeAgentTaskCheckpoint.task_id == task_id)
        .order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc())
        .first()
    )
