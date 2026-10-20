from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.db.models import CodeAgentAuditOutbox
from app.services.codeagent_tool_audit import audit_agent_tool_call


# 批量领取待发布审计，将审计记录与 outbox 完成状态在同一事务提交。
def flush_audit_outbox(db: Session, batch_size: int = 100) -> int:
    """在同一个数据库事务中发布待处理审计事件。

    PostgreSQL Worker 使用 ``FOR UPDATE SKIP LOCKED``，让多个 Worker
    跳过其他 Worker 已锁定的批次，避免等待和重复处理。
    SQLite 忽略该锁定子句，便于本地运行和单元测试。
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    now = datetime.now(timezone.utc)
    query = (
        db.query(CodeAgentAuditOutbox)
        .filter(
            CodeAgentAuditOutbox.status == "pending",
            CodeAgentAuditOutbox.available_at <= now,
        )
        .order_by(CodeAgentAuditOutbox.created_at, CodeAgentAuditOutbox.id)
    )
    if db.get_bind().dialect.name != "sqlite":
        # 跳过其他 Worker 已领取的行，让同一批审计只由一个事务发布。
        query = query.with_for_update(skip_locked=True)
    events = query.limit(batch_size).all()
    if not events:
        return 0

    try:
        for event in events:
            payload = dict(event.payload or {})
            audit_agent_tool_call(
                db=db,
                requested_by=str(payload.get("requested_by") or "system"),
                tool_name=str(payload.get("tool_name") or "unknown_tool"),
                action=str(payload.get("action") or event.event_type),
                risk_level=str(payload.get("risk_level") or "medium"),
                status=str(payload.get("status") or "recorded"),
                input_summary=dict(payload.get("input_summary") or {}),
                output_summary=dict(payload.get("output_summary") or {}),
                task_id=str(payload.get("task_id")) if payload.get("task_id") else None,
                session_id=str(payload.get("session_id")) if payload.get("session_id") else None,
                duration_ms=int(payload.get("duration_ms") or 0),
                error_message=(
                    str(payload.get("error_message")) if payload.get("error_message") else None
                ),
                tenant_id=event.tenant_id,
                permission_tags=list(event.permission_tags or []),
                record_metric=True,
                commit=False,
            )
            event.status = "published"
            event.attempt_count = int(event.attempt_count or 0) + 1
            event.published_at = now
        # 审计写入与 published 标记一起提交，避免发布状态领先于审计事实。
        db.commit()
    except Exception:
        db.rollback()
        raise
    return len(events)
