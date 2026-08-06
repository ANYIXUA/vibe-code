from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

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


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_session(
    db: Session,
    owner_username: str,
    title: str | None = None,
    tenant_id: str = DEFAULT_TENANT_ID,
) -> ChatSession:
    # 创建会话时绑定 owner，后续所有读取都要按 owner 校验归属。
    session = ChatSession(owner_username=owner_username, title=title, tenant_id=tenant_id)
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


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


def create_message(
    db: Session,
    session_id: str,
    role: str,
    content: str,
    created_by: str,
) -> ChatMessage:
    message = ChatMessage(
        session_id=session_id, role=role, content=content, created_by=created_by
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    return message


def list_session_messages(db: Session, session_id: str, limit: int = 50) -> list[ChatMessage]:
    return (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id, ChatMessage.is_deleted.is_(False))
        .order_by(ChatMessage.created_at.desc())
        .limit(limit)
        .all()
    )[::-1]


def count_session_messages(db: Session, session_id: str) -> int:
    return (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id, ChatMessage.is_deleted.is_(False))
        .count()
    )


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
) -> CodeAgentTask:
    # 保存用户选择的 agent_name，确保异步 Worker 后续仍按同一权限边界执行。
    task = CodeAgentTask(
        session_id=session_id,
        requested_by=requested_by,
        topic=topic,
        agent_name=agent_name,
        tenant_id=tenant_id,
        permission_tags=list(DEFAULT_PERMISSION_TAGS if permission_tags is None else permission_tags),
        runtime_version=runtime_version,
        parent_task_id=parent_task_id,
        sandbox_binding_id=sandbox_binding_id,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def create_codeagent_task_event(
    db: Session,
    task: CodeAgentTask,
    event_payload: dict[str, object],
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
        db.commit()
    except IntegrityError:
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


def list_codeagent_task_events(
    db: Session,
    task_id: str,
    owner_username: str,
    *,
    tenant_id: str,
    after_sequence: int | None = None,
    limit: int = 200,
) -> list[CodeAgentTaskEvent]:
    # after_sequence 用于 SSE 回放时增量读取，避免前端反复收到旧事件。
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


def list_owned_codeagent_tasks(
    db: Session,
    owner_username: str,
    *,
    tenant_id: str,
    status_filter: str | None = None,
    limit: int = 20,
) -> list[CodeAgentTask]:
    query = db.query(CodeAgentTask).filter(
        CodeAgentTask.requested_by == owner_username,
        CodeAgentTask.is_deleted.is_(False),
    )
    query = query.filter(CodeAgentTask.tenant_id == tenant_id)
    if status_filter:
        query = query.filter(CodeAgentTask.status == status_filter)
    return (
        query.order_by(CodeAgentTask.created_at.desc())
        .limit(max(1, min(limit, 100)))
        .all()
    )


def count_owned_codeagent_tasks_by_status(
    db: Session,
    owner_username: str,
    *,
    tenant_id: str,
) -> dict[str, int]:
    counts = {status: 0 for status in ("queued", "running", "completed", "failed")}
    query = db.query(CodeAgentTask.status, CodeAgentTask.id).filter(
        CodeAgentTask.requested_by == owner_username,
        CodeAgentTask.is_deleted.is_(False),
    )
    query = query.filter(CodeAgentTask.tenant_id == tenant_id)
    rows = query.all()
    for status, _task_id in rows:
        status_text = str(status or "queued")
        counts[status_text] = counts.get(status_text, 0) + 1
    return counts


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


def update_codeagent_task_success(
    db: Session,
    task: CodeAgentTask,
    plan: list[str],
    findings: list[str],
    final_report: str,
) -> CodeAgentTask:
    # 成功后清理 last_error 和 next_retry_at，任务进入终态 completed。
    task.status = "completed"
    task.plan = plan
    task.findings = findings
    task.final_report = final_report
    task.last_error = None
    task.next_retry_at = None
    db.commit()
    db.refresh(task)
    return task


def update_codeagent_task_running(db: Session, task: CodeAgentTask) -> CodeAgentTask:
    task.status = "running"
    task.next_retry_at = None
    db.commit()
    db.refresh(task)
    return task


def update_codeagent_task_waiting_confirmation(
    db: Session,
    task: CodeAgentTask,
    *,
    commit: bool = True,
) -> CodeAgentTask:
    task.status = "waiting_confirmation"
    task.last_error = None
    task.next_retry_at = None
    if commit:
        db.commit()
        db.refresh(task)
    else:
        db.flush()
    return task


def update_codeagent_task_queued_after_confirmation(
    db: Session,
    task: CodeAgentTask,
    *,
    commit: bool = True,
) -> CodeAgentTask:
    task.status = "queued"
    task.last_error = None
    # Keep a durable recovery marker until a worker actually starts the task.
    # If Redis enqueue fails after confirmation, the normal overdue-retry
    # recovery cycle will redispatch this queued task.
    task.next_retry_at = utc_now()
    if commit:
        db.commit()
        db.refresh(task)
    else:
        db.flush()
    return task


def update_codeagent_task_retry_scheduled(
    db: Session,
    task: CodeAgentTask,
    error_message: str,
    backoff_seconds: int | float,
) -> CodeAgentTask:
    # 失败但还没超过重试上限时，任务仍保持 queued，并记录下一次重试时间。
    task.status = "queued"
    task.retry_count = int(task.retry_count or 0) + 1
    task.last_error = error_message
    task.next_retry_at = utc_now() + timedelta(seconds=backoff_seconds)
    db.commit()
    db.refresh(task)
    return task


def update_codeagent_task_failed(
    db: Session,
    task: CodeAgentTask,
    error_message: str,
) -> CodeAgentTask:
    task.status = "failed"
    task.last_error = error_message
    task.final_report = ""
    db.commit()
    db.refresh(task)
    return task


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


def list_stale_running_tasks(db: Session, stale_seconds: int, limit: int) -> list[CodeAgentTask]:
    stale_before = utc_now() - timedelta(seconds=stale_seconds)
    return (
        db.query(CodeAgentTask)
        .filter(
            CodeAgentTask.status == "running",
            CodeAgentTask.is_deleted.is_(False),
            CodeAgentTask.updated_at <= stale_before,
        )
        .limit(limit)
        .all()
    )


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


def reset_codeagent_task_for_manual_replay(db: Session, task: CodeAgentTask) -> CodeAgentTask:
    task.status = "queued"
    task.next_retry_at = None
    db.commit()
    db.refresh(task)
    return task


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


def get_task_by_id(db: Session, task_id: str, include_deleted: bool = False) -> CodeAgentTask | None:
    query = db.query(CodeAgentTask).filter(CodeAgentTask.id == task_id)
    if not include_deleted:
        query = query.filter(CodeAgentTask.is_deleted.is_(False))
    return query.one_or_none()


def soft_delete_session(db: Session, session: ChatSession) -> ChatSession:
    session.is_deleted = True
    session.deleted_at = utc_now()
    session.status = "deleted"
    db.commit()
    db.refresh(session)
    return session
