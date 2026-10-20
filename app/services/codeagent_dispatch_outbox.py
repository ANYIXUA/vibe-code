"""随任务状态提交派发意图，并以至少一次语义投递到 Redis。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import or_
from app.db.models import CodeAgentTask, CodeAgentTaskDispatchOutbox
from app.services.codeagent_execution_store import begin_write


# 为任务当前状态版本暂存唯一派发意图，由外层事务连同状态变更提交。
def stage_task_dispatch(db, task, reason="state_transition"):
    db.flush()
    existing = db.query(CodeAgentTaskDispatchOutbox).filter_by( # 去重查询
        task_id=task.id, task_state_version=task.state_version, #业务主键查找已有意图
    ).one_or_none()
    if existing is not None:
        if existing.status == "pending" and reason != "state_transition":
            existing.reason = reason
        return existing
    record = CodeAgentTaskDispatchOutbox(tenant_id=task.tenant_id, task_id=task.id,
        task_state_version=task.state_version, reason=reason,
        available_at=task.next_retry_at or datetime.now(timezone.utc), status="pending") #重试任务不会立刻派发，而是等到预定的退避时间
    db.add(record)
    db.flush()
    return record


# 为数据库返回的无时区时间补充 UTC，保持派发时间比较一致。
def _utc(value):
    return value.replace(tzinfo=value.tzinfo or timezone.utc)


# 领取到期或超时的派发记录，校验任务版本后投递 Redis 并按认领标识回写结果。
def flush_task_dispatch_outbox(db, *, publisher=None, dead_letter_publisher=None, limit=100, task_id=None, now=None):
    if limit < 1:
        raise ValueError("limit must be positive")
    if publisher is None:
        from app.services.task_queue import enqueue_codeagent_task
        publisher = enqueue_codeagent_task
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=60)
    query = db.query(CodeAgentTaskDispatchOutbox).filter(or_(
        (CodeAgentTaskDispatchOutbox.status == "pending") & (CodeAgentTaskDispatchOutbox.available_at <= now),
        (CodeAgentTaskDispatchOutbox.status == "publishing") & (CodeAgentTaskDispatchOutbox.updated_at <= cutoff),
    ))
    if task_id is not None:
        query = query.filter_by(task_id=task_id)
    ids = [row.id for row in query.order_by(CodeAgentTaskDispatchOutbox.created_at).limit(limit)]
    db.rollback()
    published = 0
    for record_id in ids:
        begin_write(db)
        record = db.query(CodeAgentTaskDispatchOutbox).filter_by(id=record_id).with_for_update(skip_locked=True).one_or_none()
        if record is None or record.status not in {"pending", "publishing"}:
            db.rollback()
            continue
        if ((record.status == "publishing" and _utc(record.updated_at) > cutoff)
                or (record.status == "pending" and _utc(record.available_at) > now)):
            db.rollback()
            continue
        task = db.query(CodeAgentTask).filter_by(id=record.task_id, tenant_id=record.tenant_id).populate_existing().one_or_none()
        dead_letter = record.reason == "dead_letter"
        expected_status = "failed" if dead_letter else "queued"
        if task is None or task.is_deleted or task.status != expected_status or task.state_version != record.task_state_version:
            record.status = "canceled"
            db.commit()
            continue
        claim = str(uuid4())
        dispatch_task_id, reason = record.task_id, record.reason
        error_message, retry_count = task.last_error, int(task.retry_count or 0)
        record.status, record.delivery_claim_id = "publishing", claim
        record.attempt_count += 1
        record.updated_at = now
        # 先提交领取标识再执行 Redis I/O，避免持有数据库锁等待外部投递。
        db.commit()
        try:
            if dead_letter:
                if dead_letter_publisher is None:
                    from app.services.task_queue import push_codeagent_task_to_dlq
                    dead_letter_publisher = push_codeagent_task_to_dlq
                dead_letter_publisher(dispatch_task_id, error_message or "Task failed", retry_count, None)
            else:
                publisher(dispatch_task_id, reason=reason)
        except Exception:
            delivered = False
        else:
            delivered = True
        begin_write(db)
        # 只允许当前领取者回写，超时接管后的旧投递结果不能覆盖新状态。
        record = db.query(CodeAgentTaskDispatchOutbox).filter_by(id=record_id,
            status="publishing", delivery_claim_id=claim).with_for_update().one_or_none()
        if record is None:
            db.rollback()
            continue
        record.status = "published" if delivered else "pending"
        record.last_error = None if delivered else "redis_delivery_failed"
        record.published_at = now if delivered else None
        record.available_at = now if delivered else now + timedelta(seconds=min(60, 2 ** min(record.attempt_count, 6)))
        record.updated_at = now
        db.commit()
        published += int(delivered)
    return published
