from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.db.models import CodeAgentAuditOutbox
from app.services.codeagent_tool_audit import audit_agent_tool_call


def flush_audit_outbox(db: Session, batch_size: int = 100) -> int:
    """Publish pending audit events in one database transaction.

    PostgreSQL workers use ``FOR UPDATE SKIP LOCKED`` so several workers can
    drain the queue without waiting on or duplicating each other's batches.
    SQLite ignores the locking clause, which keeps local and unit tests simple.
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
        db.commit()
    except Exception:
        db.rollback()
        raise
    return len(events)
