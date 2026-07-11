from __future__ import annotations

import argparse
import logging
import os
import socket
import time
from datetime import timedelta

from app.core.config import get_settings
from app.core.logging import setup_logging
from app.db.session import SessionLocal, init_db
from app.services.codeagent_audit_outbox import flush_audit_outbox
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.codeagent_workflow import stream_codeagent_workflow_events
from app.services.persistence import (
    clear_codeagent_task_next_retry_at_by_task_ids,
    create_codeagent_task_event,
    create_message,
    get_task_by_id,
    list_overdue_retry_tasks,
    list_stale_running_tasks,
    utc_now,
    update_codeagent_task_failed,
    update_codeagent_task_retry_scheduled,
    update_codeagent_task_running,
    update_codeagent_task_success,
)
from app.services.task_queue import (
    CodeAgentQueueMessage,
    acknowledge_codeagent_task_message,
    claim_stale_codeagent_task_messages,
    ensure_codeagent_consumer_group,
    enqueue_codeagent_task,
    flush_due_codeagent_retries,
    push_codeagent_task_to_dlq,
    read_codeagent_task_message,
    schedule_codeagent_task_retry,
)
from app.services.users import get_user_by_username


settings = get_settings()
setup_logging(settings.log_level)
settings.validate_production_safety()
logger = logging.getLogger(__name__)
WORKER_FORCE_FAIL = os.getenv("CODEAGENT_WORKER_FORCE_FAIL", "").strip().lower() in {"1", "true", "yes", "on"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CodeAgent async task worker")
    parser.add_argument("--once", action="store_true", help="Process one message then exit.")
    return parser.parse_args()


def _build_consumer_name() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


def _task_is_running_stale(task_updated_at) -> bool:
    if not task_updated_at:
        return True
    return task_updated_at <= utc_now() - timedelta(seconds=settings.codeagent_running_timeout_seconds)


def _recover_scheduled_retries() -> None:
    due_task_ids = flush_due_codeagent_retries(settings=settings, limit=settings.codeagent_recovery_batch_size)
    if not due_task_ids:
        return
    db = SessionLocal()
    try:
        clear_codeagent_task_next_retry_at_by_task_ids(db, due_task_ids)
        logger.info("Dispatched scheduled retry tasks", extra={"count": len(due_task_ids)})
    finally:
        db.close()


def _recover_stale_tasks() -> None:
    db = SessionLocal()
    try:
        stale_running = list_stale_running_tasks(
            db,
            settings.codeagent_running_timeout_seconds,
            settings.codeagent_recovery_batch_size,
        )
        for task in stale_running:
            update_codeagent_task_retry_scheduled(db, task, "Running task timed out and was recovered.", 0)
            enqueue_codeagent_task(task.id, settings=settings, reason="stale_running_recovery")

        overdue = list_overdue_retry_tasks(
            db,
            max(30, settings.codeagent_recovery_interval_seconds * 3),
            settings.codeagent_recovery_batch_size,
        )
        dispatched = []
        for task in overdue:
            enqueue_codeagent_task(task.id, settings=settings, reason="overdue_retry_recovery")
            dispatched.append(task.id)
        if dispatched:
            clear_codeagent_task_next_retry_at_by_task_ids(db, dispatched)
    finally:
        db.close()


def _schedule_retry_or_dead_letter(db, task, queue_message: CodeAgentQueueMessage, error_message: str) -> None:
    current_retry_count = int(task.retry_count or 0)
    if current_retry_count < settings.codeagent_max_retries:
        backoff_seconds = settings.codeagent_retry_backoff_seconds * (2**current_retry_count)
        update_codeagent_task_retry_scheduled(db, task, error_message, backoff_seconds)
        schedule_codeagent_task_retry(task.id, settings=settings, delay_seconds=backoff_seconds)
        return
    update_codeagent_task_failed(db, task, error_message)
    push_codeagent_task_to_dlq(
        task.id,
        error_message,
        int(task.retry_count or 0),
        queue_message.message_id,
        settings=settings,
    )


def _resolve_task_user_role(db, task) -> str:
    try:
        user = get_user_by_username(db, task.requested_by)
    except AttributeError:
        return "user"
    return user.role if user else "user"


def _run_workflow_with_event_persistence(db, task) -> dict[str, object]:
    completed_result: dict[str, object] | None = None
    user_role = _resolve_task_user_role(db, task)
    gateway = ToolPolicyGateway(db=db)

    try:
        event_iter = stream_codeagent_workflow_events(
            task.topic,
            task.requested_by,
            agent_name=getattr(task, "agent_name", "general"),
            user_role=user_role,
            tool_gateway=gateway,
            task_id=task.id,
            session_id=task.session_id,
            tenant_id=getattr(task, "tenant_id", "default"),
            permission_tags=list(getattr(task, "permission_tags", None) or ["public"]),
        )
    except TypeError as exc:
        if "unexpected keyword argument" not in str(exc):
            raise
        event_iter = stream_codeagent_workflow_events(
            task.topic,
            task.requested_by,
            agent_name=getattr(task, "agent_name", "general"),
        )

    for event in event_iter:
        create_codeagent_task_event(db, task, event)
        if event.get("event") == "failed":
            raise RuntimeError(str(event.get("error") or event.get("message") or "CodeAgent workflow failed."))
        if event.get("event") == "completed":
            completed_result = dict(event.get("result") or {})
    if completed_result is None:
        raise RuntimeError("CodeAgent workflow finished without completed event.")
    return completed_result


def process_queue_message(queue_message: CodeAgentQueueMessage) -> bool:
    db = SessionLocal()
    try:
        task = get_task_by_id(db, queue_message.task_id, include_deleted=True)
        if not task or task.is_deleted or task.status in {"completed", "failed"}:
            return True

        if task.status == "queued" and task.next_retry_at and task.next_retry_at > utc_now():
            schedule_codeagent_task_retry(task.id, settings=settings, run_at_timestamp=task.next_retry_at.timestamp())
            return True

        if task.status == "running" and not _task_is_running_stale(task.updated_at):
            return False

        update_codeagent_task_running(db, task)
        if WORKER_FORCE_FAIL:
            raise RuntimeError("Forced worker failure.")

        result = _run_workflow_with_event_persistence(db, task)
        update_codeagent_task_success(
            db,
            task,
            result.get("plan", []),
            result.get("findings", []),
            result.get("final_report", ""),
        )
        create_message(db, task.session_id, "assistant", result.get("final_report", ""), task.requested_by)
        return True
    except Exception as exc:
        task = get_task_by_id(db, queue_message.task_id, include_deleted=True)
        if task and not task.is_deleted and task.status != "completed":
            _schedule_retry_or_dead_letter(db, task, queue_message, str(exc))
        logger.exception("Worker failed to process task", extra={"task_id": queue_message.task_id})
        return True
    finally:
        db.close()


def _process_and_ack(queue_message: CodeAgentQueueMessage) -> None:
    if process_queue_message(queue_message):
        acknowledge_codeagent_task_message(queue_message.message_id, settings=settings)


def _run_recovery_cycle() -> None:
    _recover_scheduled_retries()
    _recover_stale_tasks()
    db = SessionLocal()
    try:
        published = flush_audit_outbox(db, batch_size=settings.codeagent_recovery_batch_size)
        if published:
            logger.info("Published tool audit outbox", extra={"count": published})
    finally:
        db.close()


def _consume_single_batch(consumer_name: str) -> bool:
    reclaimed_messages = claim_stale_codeagent_task_messages(
        consumer_name,
        settings=settings,
        count=max(1, min(20, settings.codeagent_recovery_batch_size)),
    )
    for message in reclaimed_messages:
        _process_and_ack(message)
        return True
    queue_message = read_codeagent_task_message(consumer_name, settings=settings)
    if queue_message:
        _process_and_ack(queue_message)
        return True
    return False


def main() -> None:
    args = parse_args()
    init_db()
    ensure_codeagent_consumer_group(settings=settings)
    consumer_name = _build_consumer_name()
    if args.once:
        _run_recovery_cycle()
        _consume_single_batch(consumer_name)
        return
    last_recovery_at = 0.0
    while True:
        try:
            now = time.monotonic()
            if now - last_recovery_at >= settings.codeagent_recovery_interval_seconds:
                _run_recovery_cycle()
                last_recovery_at = now
            _consume_single_batch(consumer_name)
        except KeyboardInterrupt:
            break
        except Exception:
            logger.exception("Worker loop error")
            time.sleep(1)


if __name__ == "__main__":
    main()
