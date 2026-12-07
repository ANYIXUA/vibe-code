from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select, or_, and_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.retry import ExponentialBackoff
from app.core.runtime import RuntimeContextNotBound, get_runtime
from app.db.models import (
    CURRENT_RUNTIME_VERSION,
    DEFAULT_PERMISSION_TAGS,
    DEFAULT_TENANT_ID,
    AgentToolAuditLog,
    ChatMessage,
    ChatSession,
    CodeAgentTask,
    CodeAgentTaskEvent,
)


logger = logging.getLogger(__name__)
TASK_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
ALLOWED_TASK_TRANSITIONS = {
    "queued": frozenset({"queued", "running", "waiting_confirmation", "failed", "cancelled"}),
    "running": frozenset({"running", "queued", "waiting_confirmation", "completed", "failed", "cancelled"}),
    "waiting_confirmation": frozenset({"queued", "failed", "cancelled"}),
    "completed": frozenset(), "failed": frozenset(), "cancelled": frozenset(),
}
_TASK_TRANSITION_FIELDS = frozenset(
    {
        "retry_count",
        "last_error",
        "next_retry_at",
        "plan",
        "findings",
        "final_report",
        "execution_claim_id",
        "cancel_requested_at", "heartbeat_at", "lease_expires_at",
    }
)
_TASK_EXCLUSIVE_CLAIM_TARGETS = {"running": "execution_claim_id"}
_EXPECTED_CLAIM_UNSET = object()


class TaskStateConflict(RuntimeError):
    # 保存任务状态竞争的尝试次数和当前状态，供调用方明确处理冲突。
    def __init__(
        self,
        task_id: str,
        *,
        attempts: int,
        current_status: str | None = None,
    ) -> None:
        super().__init__(f"CodeAgent task state conflict: {task_id}")
        self.task_id = task_id
        self.attempts = attempts
        self.current_status = current_status


# 读取状态迁移的退避与重试上限，未绑定运行时时只进行一次尝试。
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


# 限制状态迁移可写字段，避免绕过统一状态机修改其他任务属性。
def _validate_task_transition_updates(updates: Mapping[str, object]) -> None:
    unsupported_fields = sorted(set(updates) - _TASK_TRANSITION_FIELDS)
    if unsupported_fields:
        raise ValueError(
            f"Unsupported task transition fields: {', '.join(unsupported_fields)}"
        )


# 进入 running 状态必须携带有效执行认领，确保单个执行者持有任务。
def _validate_exclusive_task_claim(
    next_status: str,
    updates: Mapping[str, object],
) -> None:
    if next_status not in _TASK_EXCLUSIVE_CLAIM_TARGETS:
        return
    claim_id = updates.get("execution_claim_id")
    if (
        not isinstance(claim_id, str)
        or not claim_id.strip()
        or len(claim_id) > 64
    ):
        raise ValueError(
            "execution_claim_id must be a non-empty string of at most 64 characters "
            f"when transitioning to {next_status}"
        )


# 支持根据最新任务动态计算更新值，并统一校验可写字段。
def _resolve_task_transition_updates(
    updates: Mapping[str, object] | Callable[[CodeAgentTask], Mapping[str, object]],
    task: CodeAgentTask | None,
) -> dict[str, object]:
    if callable(updates):
        if task is None:
            return {}
        resolved = dict(updates(task))
    else:
        resolved = dict(updates)
    _validate_task_transition_updates(resolved)
    return resolved


# 规范时间后比较目标字段，识别已由同一请求完成的幂等迁移。
def _transition_values_match(task: CodeAgentTask, updates: Mapping[str, object]) -> bool:
    for name, expected in updates.items():
        actual = getattr(task, name)
        if isinstance(actual, datetime) and isinstance(expected, datetime):
            actual = actual.replace(tzinfo=actual.tzinfo or timezone.utc)
            expected = expected.replace(tzinfo=expected.tzinfo or timezone.utc)
        if actual != expected:
            return False
    return True


# 失效 ORM 身份映射缓存，读取最新任务状态用于竞争判断。
def _load_task_fresh(db: Session, task_id: str) -> CodeAgentTask | None:
    db.expire_all()
    return db.query(CodeAgentTask).filter(CodeAgentTask.id == task_id).one_or_none()


# 将版本、来源状态、执行认领和取消标记纳入条件，原子推进任务版本。
def _conditional_task_update(
    db: Session,
    *,
    task_id: str,
    observed_version: int,
    expected_claim_id: object,
    allowed_statuses: Collection[str],
    next_status: str,
    updates: Mapping[str, object],
) -> int:
    values: dict[Any, object] = {
        CodeAgentTask.status: next_status,
        CodeAgentTask.state_version: CodeAgentTask.state_version + 1,
    }
    values.update({getattr(CodeAgentTask, name): value for name, value in updates.items()})
    query = db.query(CodeAgentTask).filter(
        CodeAgentTask.id == task_id,
        CodeAgentTask.state_version == observed_version,
        CodeAgentTask.status.in_(tuple(allowed_statuses)),
    )
    if expected_claim_id is not _EXPECTED_CLAIM_UNSET:
        query = query.filter(CodeAgentTask.execution_claim_id == expected_claim_id)
    if next_status != "cancelled":
        query = query.filter(CodeAgentTask.cancel_requested_at.is_(None))
    return int(query.update(values, synchronize_session=False))


# 统一推进合法状态迁移，并将公开事件、审计意图及重新派发意图一起持久化。
def transition_codeagent_task(
    db: Session,
    task_id: str,
    *,
    expected_version: int,
    allowed_statuses: Collection[str],
    next_status: str,
    updates: Mapping[str, object] | Callable[[CodeAgentTask], Mapping[str, object]],
    expected_claim_id: object = _EXPECTED_CLAIM_UNSET,
    retry_policy: ExponentialBackoff | None = None,
    sleep: Callable[[float], object] = time.sleep,
    max_attempts: int | None = None,
    commit: bool = True,
    failure_payload: dict[str, object] | None = None,
) -> CodeAgentTask:
    if not callable(updates):
        _validate_task_transition_updates(updates)
        _validate_exclusive_task_claim(next_status, updates)
    if not allowed_statuses:
        raise ValueError("allowed_statuses must not be empty")
    if any(next_status not in ALLOWED_TASK_TRANSITIONS.get(source, ()) for source in allowed_statuses):
        raise ValueError(f"Illegal task transition to {next_status}")
    default_policy, default_attempts = _default_transition_retry()
    active_policy = retry_policy or default_policy
    attempt_limit = default_attempts if max_attempts is None else max_attempts
    if attempt_limit < 1:
        raise ValueError("max_attempts must be at least 1")

    observed_version = expected_version
    for attempt in range(1, attempt_limit + 1):
        source_task = _load_task_fresh(db, task_id) if callable(updates) else None
        resolved_updates = _resolve_task_transition_updates(updates, source_task)
        if next_status != "running":
            resolved_updates.update(heartbeat_at=None, lease_expires_at=None)
        _validate_exclusive_task_claim(next_status, resolved_updates)
        updated = _conditional_task_update(
            db,
            task_id=task_id,
            observed_version=observed_version,
            expected_claim_id=expected_claim_id,
            allowed_statuses=allowed_statuses,
            next_status=next_status,
            updates=resolved_updates,
        )
        if updated == 1:
            db.flush()
            task = _load_task_fresh(db, task_id)
            if task is None:
                db.rollback()
                raise TaskStateConflict(task_id, attempts=attempt)
            from app.services.codeagent_execution_store import append_execution_event
            from app.services.codeagent_dispatch_outbox import stage_task_dispatch
            # 状态、公开事件及审计意图共用当前事务，queued 还需暂存 Redis 派发意图。
            append_execution_event(db, task, f"task_{next_status}", "task_state",
                f"Task state changed to {next_status}.", {"status": next_status, "state_version": task.state_version})
            if next_status == "failed":
                append_execution_event(db, task, "failed", "attachment" if failure_payload else "task_state", "Task failed.",
                    {"status": "failed", "retryable": False, "error": task.last_error, **(failure_payload or {})})
            if next_status == "queued":
                stage_task_dispatch(db, task)
            if commit:
                db.commit()
            task = _load_task_fresh(db, task_id)
            if task is None:
                db.rollback()
                raise TaskStateConflict(task_id, attempts=attempt)
            if attempt > 1:
                logger.info(
                    "Task state transition succeeded after retry",
                    extra={
                        "event": "task_state_transition_retried",
                        "component": "persistence",
                        "task_id": task_id,
                        "attempt": attempt,
                        "retry_delay_ms": 0,
                    },
                )
            return task

        db.rollback()
        current = _load_task_fresh(db, task_id)
        current_status = None if current is None else str(current.status)
        current_updates = _resolve_task_transition_updates(updates, current)
        exclusive_claim_field = _TASK_EXCLUSIVE_CLAIM_TARGETS.get(next_status)
        ownership_matches = (
            expected_claim_id is _EXPECTED_CLAIM_UNSET
            or (
                current is not None
                and current.execution_claim_id == expected_claim_id
            )
        )
        if current is not None and current_status == next_status:
            claim_matches = True
            if exclusive_claim_field is not None:
                requested_claim = str(current_updates.get(exclusive_claim_field) or "")
                persisted_claim = str(getattr(current, exclusive_claim_field) or "")
                claim_matches = bool(requested_claim) and requested_claim == persisted_claim
            if (
                ownership_matches
                and claim_matches
                and _transition_values_match(current, current_updates)
            ):
                return current
        incompatible = (
            current is None
            or current_status in TASK_TERMINAL_STATUSES
            or current_status not in allowed_statuses
            or not ownership_matches
            or (current.cancel_requested_at is not None and next_status != "cancelled")
            or (exclusive_claim_field is not None and current_status == next_status)
        )
        if incompatible or attempt >= attempt_limit:
            logger.warning(
                "Task state transition conflict",
                extra={
                    "event": "task_state_transition_exhausted",
                    "component": "persistence",
                    "task_id": task_id,
                    "attempt": attempt,
                    "retry_delay_ms": 0,
                    "error_code": "TASK_STATE_CONFLICT",
                },
            )
            raise TaskStateConflict(
                task_id,
                attempts=attempt,
                current_status=current_status,
            )

        delay = active_policy.delay_for_attempt(attempt)
        logger.warning(
            "Retrying task state transition",
            extra={
                "event": "task_state_transition_conflict",
                "component": "persistence",
                "task_id": task_id,
                "attempt": attempt,
                "retry_delay_ms": round(delay * 1000),
                "error_code": "TASK_STATE_CONFLICT",
            },
        )
        sleep(delay)
        observed_version = int(current.state_version)

    raise AssertionError("unreachable")


# 获取带时区的 UTC 当前时间，统一任务时间字段的基准。
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# 创建并提交绑定用户与租户的会话，刷新数据库生成的字段。
def create_session(
    db: Session,
    owner_username: str,
    title: str | None = None,
    tenant_id: str = DEFAULT_TENANT_ID,
    *, commit: bool = True,
) -> ChatSession:
    # 创建会话时绑定 owner，后续所有读取都要按 owner 校验归属。
    session = ChatSession(owner_username=owner_username, title=title, tenant_id=tenant_id)
    db.add(session)
    db.commit() if commit else db.flush()
    db.refresh(session)
    return session


# 按会话标识、用户及租户读取未删除会话，作为访问归属边界。
def get_owned_session(
    db: Session,
    session_id: str,
    owner_username: str,
    *,
    tenant_id: str,
) -> ChatSession | None:
    # 只返回当前用户自己的未删除会话，防止 session_id 越权访问。
    query = db.query(ChatSession).filter(
        ChatSession.id == session_id,
        ChatSession.owner_username == owner_username,
        ChatSession.is_deleted.is_(False),
    )
    return query.filter(ChatSession.tenant_id == tenant_id).one_or_none()


# 保存会话消息，并按调用方要求提交或仅刷新到当前事务。
def create_message(
    db: Session,
    session_id: str,
    role: str,
    content: str,
    created_by: str,
    *, commit: bool = True,
) -> ChatMessage:
    message = ChatMessage(
        session_id=session_id, role=role, content=content, created_by=created_by
    )
    db.add(message)
    try:
        db.commit() if commit else db.flush()
        db.refresh(message)
        return message
    except:
        if commit:
            db.rollback()   # 只有自己负责提交时才回滚
        raise


# 获取最近的未删除消息，并恢复为时间正序供上下文组装。
def list_session_messages(db: Session, session_id: str, limit: int = 50) -> list[ChatMessage]:
    return (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id, ChatMessage.is_deleted.is_(False))
        .order_by(ChatMessage.created_at.desc())
        .limit(limit)
        .all()
    )[::-1]


# 统计会话内未删除消息数量。
def count_session_messages(db: Session, session_id: str) -> int:
    return (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id, ChatMessage.is_deleted.is_(False))
        .count()
    )


# 创建绑定身份与沙箱的任务，并在同一事务暂存创建事件及派发意图。
def create_codeagent_task(
    db: Session,
    session_id: str,
    requested_by: str,
    topic: str,
    agent_name: str = "general",
    tenant_id: str = DEFAULT_TENANT_ID,
    permission_tags: list[str] | None = None,
    runtime_version: str = CURRENT_RUNTIME_VERSION,
    parent_task_id: str | None = None,
    sandbox_binding_id: str | None = None,
    *,
    commit: bool = True,
    web_search: bool | None = None,
    skill_snapshot: dict[str, str] | None = None,
    repository_reading: bool = False,
    immediate_answer: str | None = None,
    saved_notice: str | None = None,
) -> CodeAgentTask:
    # 保存用户选择的 agent_name，确保异步 Worker 后续仍按同一权限边界执行。
    task = CodeAgentTask(
        session_id=session_id,
        requested_by=requested_by,
        topic=topic,
        web_search=web_search,
        repository_reading=repository_reading,
        skill_snapshot=skill_snapshot,
        agent_name=agent_name,
        tenant_id=tenant_id,
        permission_tags=list(DEFAULT_PERMISSION_TAGS if permission_tags is None else permission_tags),
        runtime_version=runtime_version,
        parent_task_id=parent_task_id,
        sandbox_binding_id=sandbox_binding_id,
        created_at=utc_now(),
    )
    db.add(task)
    from app.services.codeagent_execution_store import append_execution_event
    from app.services.codeagent_dispatch_outbox import stage_task_dispatch
    db.flush()
    append_execution_event(db, task, "task_created", "task_state", "Task was accepted.")
    if saved_notice:
        append_execution_event(db, task, "repository_setting_saved", "task_state", saved_notice)
    if immediate_answer:
        task.status = "completed"
        task.final_report = immediate_answer
        append_execution_event(db, task, "completed", "task_state", immediate_answer,
                               {"result": {"final_report": immediate_answer}})
    else:
        stage_task_dispatch(db, task, "codeagent_fork" if parent_task_id else "codeagent_request")
    db.commit() if commit else db.flush()
    db.refresh(task)
    return task


# 按任务与序号幂等保存事件，提交时发生唯一约束竞争则读取已有记录。
def create_codeagent_task_event(
    db: Session,
    task: CodeAgentTask,
    event_payload: dict[str, object],
    *, commit: bool = True,
) -> CodeAgentTaskEvent:
    # sequence 在同一 task 内唯一；重复写入时直接返回已有事件，保证事件持久化幂等。
    sequence = int(event_payload.get("sequence") or 0)
    existing = (
        db.query(CodeAgentTaskEvent)
        .filter(
            CodeAgentTaskEvent.task_id == task.id,
            CodeAgentTaskEvent.sequence == sequence,
        )
        .one_or_none()
    )
    if existing:
        return existing
    event = CodeAgentTaskEvent(
        task_id=task.id,
        session_id=task.session_id,
        requested_by=task.requested_by,
        tenant_id=task.tenant_id,
        permission_tags=list(task.permission_tags or []),
        sequence=sequence,
        event=str(event_payload.get("event") or "message"),
        stage=str(event_payload.get("stage") or "workflow"),
        message=str(event_payload.get("message") or ""),
        payload=dict(event_payload),
    )
    db.add(event)
    try:
        db.commit() if commit else db.flush()
    except IntegrityError:
        if not commit:
            raise
        db.rollback()
        return (
            db.query(CodeAgentTaskEvent)
            .filter(
                CodeAgentTaskEvent.task_id == task.id,
                CodeAgentTaskEvent.sequence == sequence,
            )
            .one()
        )
    db.refresh(event)
    return event


# 按用户与租户增量读取有界事件序列，支持 WebSocket 断线回放。
def list_codeagent_task_events(
    db: Session,
    task_id: str,
    owner_username: str,
    *,
    tenant_id: str,
    after_sequence: int | None = None,
    limit: int = 200,
) -> list[CodeAgentTaskEvent]:
    # after_sequence 用于 WebSocket 回放时增量读取，避免前端反复收到旧事件。
    query = db.query(CodeAgentTaskEvent).filter(
        CodeAgentTaskEvent.task_id == task_id,
        CodeAgentTaskEvent.requested_by == owner_username,
    )
    query = query.filter(CodeAgentTaskEvent.tenant_id == tenant_id)
    if after_sequence is not None:
        query = query.filter(CodeAgentTaskEvent.sequence > after_sequence)
    return (
        query.order_by(CodeAgentTaskEvent.sequence.asc())
        .limit(max(1, min(limit, 500)))
        .all()
    )


# 按用户、租户及可选状态查询最近未删除任务，并限制列表大小。
def list_owned_codeagent_tasks(
    db: Session,
    owner_username: str,
    *,
    tenant_id: str,
    status_filter: str | None = None,
    limit: int = 20,
    latest_per_session: bool = False,
) -> list[CodeAgentTask]:
    query = db.query(CodeAgentTask).filter(
        CodeAgentTask.requested_by == owner_username,
        CodeAgentTask.is_deleted.is_(False),
    )
    query = query.filter(CodeAgentTask.tenant_id == tenant_id)
    if status_filter:
        query = query.filter(CodeAgentTask.status == status_filter)
    if latest_per_session:
        ranked = query.with_entities(
            CodeAgentTask.id.label("task_id"),
            func.row_number().over(
                partition_by=CodeAgentTask.session_id,
                order_by=(CodeAgentTask.created_at.desc(), CodeAgentTask.id.desc()),
            ).label("session_rank"),
        ).subquery()
        query = query.join(ranked, ranked.c.task_id == CodeAgentTask.id).filter(
            ranked.c.session_rank == 1,
        )
    return (
        query.order_by(CodeAgentTask.created_at.desc())
        .limit(max(1, min(limit, 100)))
        .all()
    )


# 按用户和租户统计各任务状态数量，过滤已删除任务。
def count_owned_codeagent_tasks_by_status(
    db: Session,
    owner_username: str,
    *,
    tenant_id: str,
) -> dict[str, int]:
    counts = {status: 0 for status in ("queued", "running", "completed", "failed")}
    rows = db.execute(
        select(CodeAgentTask.status, func.count(CodeAgentTask.id))
        .where(
            CodeAgentTask.requested_by == owner_username,
            CodeAgentTask.tenant_id == tenant_id,
            CodeAgentTask.is_deleted.is_(False),
        )
        .group_by(CodeAgentTask.status)
    ).all()
    for status, total in rows:
        status_text = str(status or "queued")
        counts[status_text] = counts.get(status_text, 0) + int(total)
    return counts


# 将持久化事件及归属字段转换为接口载荷，时间统一为 ISO 格式。
def serialize_codeagent_task_event(event: CodeAgentTaskEvent) -> dict[str, object]:
    return {
        "id": event.id,
        "task_id": event.task_id,
        "session_id": event.session_id,
        "requested_by": event.requested_by,
        "tenant_id": event.tenant_id,
        "permission_tags": event.permission_tags,
        "sequence": event.sequence,
        "event": event.event,
        "stage": event.stage,
        "message": event.message,
        "payload": event.payload,
        "created_at": event.created_at.isoformat() if event.created_at else None,
    }


# 保存统一工具审计记录，可与调用方业务事务共同提交。
def create_agent_tool_audit_log(
    db: Session,
    requested_by: str,
    tool_name: str,
    action: str,
    risk_level: str,
    status: str,
    input_summary: dict,
    output_summary: dict,
    task_id: str | None = None,
    session_id: str | None = None,
    duration_ms: int = 0,
    error_message: str | None = None,
    tenant_id: str = DEFAULT_TENANT_ID,
    permission_tags: list[str] | None = None,
    commit: bool = True,
) -> AgentToolAuditLog:
    # 工具审计和业务执行解耦，任何工具调用都可以统一落到这张表。
    audit = AgentToolAuditLog(
        requested_by=requested_by,
        tenant_id=tenant_id,
        permission_tags=list(DEFAULT_PERMISSION_TAGS if permission_tags is None else permission_tags),
        tool_name=tool_name,
        action=action,
        risk_level=risk_level,
        status=status,
        input_summary=input_summary,
        output_summary=output_summary,
        task_id=task_id,
        session_id=session_id,
        duration_ms=duration_ms,
        error_message=error_message,
    )
    db.add(audit)
    if commit:
        db.commit()
        db.refresh(audit)
    else:
        db.flush()
    return audit


# 仅允许当前执行者将运行中任务置为完成，并保存最终结果及清理重试标记。
def update_codeagent_task_success(
    db: Session,
    task: CodeAgentTask,
    plan: list[str],
    findings: list[str],
    final_report: str,
    *,
    required_claim_id: str,
) -> CodeAgentTask:
    # 成功后清理 last_error 和 next_retry_at，任务进入终态 completed。
    return transition_codeagent_task(
        db,
        task.id,
        expected_version=int(task.state_version or 0),
        expected_claim_id=required_claim_id,
        allowed_statuses={"running"},
        next_status="completed",
        updates={
            "plan": list(plan),
            "findings": list(findings),
            "final_report": final_report,
            "last_error": None,
            "next_retry_at": None,
            "execution_claim_id": required_claim_id,
        },
    )


# 为排队任务取得执行认领并建立心跳及租约截止时间。
def update_codeagent_task_running(
    db: Session,
    task: CodeAgentTask,
    *,
    claim_id: str,
) -> CodeAgentTask:
    now = utc_now()
    try:
        lease_seconds = get_runtime().settings.codeagent_running_timeout_seconds
    except RuntimeContextNotBound:
        lease_seconds = 300
    return transition_codeagent_task(
        db,
        task.id,
        expected_version=int(task.state_version or 0),
        allowed_statuses={"queued"},
        next_status="running",
        updates={"next_retry_at": None, "execution_claim_id": claim_id,
                 "heartbeat_at": now, "lease_expires_at": now + timedelta(seconds=lease_seconds)},
    )


# 在执行认领匹配时暂停活动任务，并释放执行权和重试时间。
def update_codeagent_task_waiting_confirmation(
    db: Session,
    task: CodeAgentTask,
    *,
    required_claim_id: str | None,
    commit: bool = True,
) -> CodeAgentTask:
    return transition_codeagent_task(
        db,
        task.id,
        expected_version=int(task.state_version or 0),
        expected_claim_id=required_claim_id,
        allowed_statuses={"queued", "running"},
        next_status="waiting_confirmation",
        updates={
            "last_error": None,
            "next_retry_at": None,
            "execution_claim_id": None,
        },
        commit=commit,
    )


# 确认后重新排队并保留恢复时间标记，使投递失败可由后台恢复。
def update_codeagent_task_queued_after_confirmation(
    db: Session,
    task: CodeAgentTask,
    *,
    required_claim_id: None,
    commit: bool = True,
) -> CodeAgentTask:
    # 在 Worker 真正开始任务前保留持久化恢复标记。
    # 若确认后 Redis 投递失败，常规逾期重试恢复周期可再次派发该排队任务。
    return transition_codeagent_task(
        db,
        task.id,
        expected_version=int(task.state_version or 0),
        expected_claim_id=required_claim_id,
        allowed_statuses={"waiting_confirmation"},
        next_status="queued",
        updates={
            "last_error": None,
            "next_retry_at": utc_now(),
            "execution_claim_id": None,
        },
        commit=commit,
    )


# 将可重试任务重新排队，依据最新记录增加次数并设置退避时间。
def update_codeagent_task_retry_scheduled(
    db: Session,
    task: CodeAgentTask,
    error_message: str,
    backoff_seconds: int | float,
    *,
    required_claim_id: str | None,
) -> CodeAgentTask:
    # 失败但还没超过重试上限时，任务仍保持 queued，并记录下一次重试时间。
    # 从重新读取的任务计算重试次数，避免状态竞争时覆盖其他已记录的重试。
    def retry_updates(current: CodeAgentTask) -> Mapping[str, object]:
        return {
            "retry_count": int(current.retry_count or 0) + 1,
            "last_error": error_message,
            "next_retry_at": utc_now() + timedelta(seconds=backoff_seconds),
            "execution_claim_id": None,
        }

    return transition_codeagent_task(
        db,
        task.id,
        expected_version=int(task.state_version or 0),
        expected_claim_id=required_claim_id,
        allowed_statuses={"queued", "running"},
        next_status="queued",
        updates=retry_updates,
    )


# 在执行认领匹配时将活动任务置为失败终态，并清理报告和重试时间。
def update_codeagent_task_failed(
    db: Session,
    task: CodeAgentTask,
    error_message: str,
    *,
    required_claim_id: str | None,
    commit: bool = True,
) -> CodeAgentTask:
    return transition_codeagent_task(
        db,
        task.id,
        expected_version=int(task.state_version or 0),
        expected_claim_id=required_claim_id,
        allowed_statuses={"queued", "running", "waiting_confirmation"},
        next_status="failed",
        updates={
            "last_error": error_message,
            "final_report": "",
            "execution_claim_id": required_claim_id,
            "next_retry_at": None,
        },
        commit=commit,
    )


# 批量清除指定任务的重试时间，并提交清理结果。
def clear_codeagent_task_next_retry_at_by_task_ids(db: Session, task_ids: list[str]) -> int:
    if not task_ids:
        return 0
    updated = (
        db.query(CodeAgentTask)
        .filter(CodeAgentTask.id.in_(task_ids))
        .update({CodeAgentTask.next_retry_at: None}, synchronize_session=False)
    )
    db.commit()
    return int(updated)


# 查询租约过期或旧数据中长期未更新的运行任务，供恢复周期处理。
def list_stale_running_tasks(db: Session, stale_seconds: int, limit: int) -> list[CodeAgentTask]:
    stale_before = utc_now() - timedelta(seconds=stale_seconds)
    return (
        db.query(CodeAgentTask)
        .filter(
            CodeAgentTask.status == "running",
            CodeAgentTask.is_deleted.is_(False),
            or_(CodeAgentTask.lease_expires_at <= utc_now(),
                and_(CodeAgentTask.lease_expires_at.is_(None), CodeAgentTask.updated_at <= stale_before)),
        )
        .limit(limit)
        .all()
    )


# 查询重试时间已超出容忍窗口的排队任务，供持久化恢复流程重新派发。
def list_overdue_retry_tasks(db: Session, overdue_seconds: int, limit: int) -> list[CodeAgentTask]:
    overdue_before = utc_now() - timedelta(seconds=overdue_seconds)
    return (
        db.query(CodeAgentTask)
        .filter(
            CodeAgentTask.status == "queued",
            CodeAgentTask.is_deleted.is_(False),
            CodeAgentTask.next_retry_at.is_not(None),
            CodeAgentTask.next_retry_at <= overdue_before,
        )
        .limit(limit)
        .all()
    )


# 拒绝重新打开终态任务，要求以派生新任务的方式重新运行。
def reset_codeagent_task_for_manual_replay(db: Session, task: CodeAgentTask) -> CodeAgentTask:
    raise ValueError("Terminal tasks cannot be reopened; fork a new task for a rerun.")


# 仅由持有有效认领且租约未过期的执行者原子续租并更新心跳。
def renew_codeagent_task_lease(db: Session, task_id: str, claim_id: str, lease_seconds: float) -> bool:
    now = utc_now()
    changed = db.query(CodeAgentTask).filter(
        CodeAgentTask.id == task_id, CodeAgentTask.status == "running",
        CodeAgentTask.execution_claim_id == claim_id, CodeAgentTask.is_deleted.is_(False),
        or_(CodeAgentTask.lease_expires_at.is_(None), CodeAgentTask.lease_expires_at > now),
    ).update({CodeAgentTask.heartbeat_at: now,
              CodeAgentTask.lease_expires_at: now + timedelta(seconds=lease_seconds)}, synchronize_session=False)
    db.commit()
    return changed == 1


# 在任务行锁内记录取消意图，排队或待确认任务立即进入取消终态。
def request_codeagent_task_cancel(db: Session, task: CodeAgentTask) -> CodeAgentTask:
    from app.services.codeagent_execution_store import append_execution_event
    task = db.query(CodeAgentTask).filter_by(id=task.id).populate_existing().with_for_update().one()
    if task.status in TASK_TERMINAL_STATUSES or task.cancel_requested_at is not None:
        db.rollback()
        return task
    task.cancel_requested_at = utc_now()
    task.state_version += 1
    db.flush()
    # 取消请求与公开事件共同提交，运行中的 Worker 通过认领和取消条件停止后续迁移。
    append_execution_event(db, task, "cancel_requested", "task_state", "Task cancellation requested.",
        {"status": task.status})
    if task.status in {"queued", "waiting_confirmation"}:
        task = cancel_codeagent_task(db, task, required_claim_id=task.execution_claim_id, commit=False)
    db.commit()
    db.refresh(task)
    return task


# 通过统一状态机取消活动任务，并清除重试时间及执行认领。
def cancel_codeagent_task(db: Session, task: CodeAgentTask, *, required_claim_id: str | None,
                          commit: bool = True) -> CodeAgentTask:
    return transition_codeagent_task(db, task.id, expected_version=task.state_version,
        expected_claim_id=required_claim_id, allowed_statuses={"queued", "running", "waiting_confirmation"},
        next_status="cancelled", updates={"next_retry_at": None, "execution_claim_id": None}, commit=commit)


# 按任务、用户和租户读取未删除任务，供详情及事件接口校验归属。
def get_owned_task(
    db: Session,
    task_id: str,
    owner_username: str,
    *,
    tenant_id: str,
) -> CodeAgentTask | None:
    # 所有任务详情和事件接口都通过这个函数做 owner 过滤。
    query = db.query(CodeAgentTask).filter(
        CodeAgentTask.id == task_id,
        CodeAgentTask.requested_by == owner_username,
        CodeAgentTask.is_deleted.is_(False),
    )
    return query.filter(CodeAgentTask.tenant_id == tenant_id).one_or_none()


def list_codeagent_task_ancestors(
    db: Session, task: CodeAgentTask, *, limit: int | None = None,
) -> list[CodeAgentTask]:
    """Follow the selected conversation branch from oldest to newest."""
    if not task.parent_task_id:
        return []
    by_id = None
    if limit is None:
        # Reopen the whole conversation in one read, even for long threads.
        candidates = db.query(CodeAgentTask).filter_by(
            session_id=task.session_id,
            requested_by=task.requested_by,
            tenant_id=task.tenant_id,
            is_deleted=False,
        ).all()
        by_id = {candidate.id: candidate for candidate in candidates}
    ancestors = []
    seen = {task.id}
    parent_id = task.parent_task_id
    while parent_id and parent_id not in seen:
        if limit is not None and len(ancestors) >= limit:
            break
        parent = by_id.get(parent_id) if by_id is not None else get_owned_task(
            db, parent_id, task.requested_by, tenant_id=task.tenant_id,
        )
        if (parent is None or parent.session_id != task.session_id
                or set(parent.permission_tags or []) != set(task.permission_tags or [])):
            break
        ancestors.append(parent)
        seen.add(parent_id)
        parent_id = parent.parent_task_id
    return list(reversed(ancestors))


# 按标识读取内部任务，默认过滤已删除记录。
def get_task_by_id(db: Session, task_id: str, include_deleted: bool = False) -> CodeAgentTask | None:
    query = db.query(CodeAgentTask).filter(CodeAgentTask.id == task_id)
    if not include_deleted:
        query = query.filter(CodeAgentTask.is_deleted.is_(False))
    return query.one_or_none()


# 标记会话为已删除并记录时间，使后续归属查询不再返回该会话。
def soft_delete_session(db: Session, session: ChatSession) -> ChatSession:
    session.is_deleted = True
    session.deleted_at = utc_now()
    session.status = "deleted"
    db.commit()
    db.refresh(session)
    return session
