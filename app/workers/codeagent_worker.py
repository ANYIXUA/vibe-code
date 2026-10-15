from __future__ import annotations

import argparse
import logging
import os
import random
import socket
import time
import uuid
import threading
from dataclasses import replace
from collections.abc import Callable
from datetime import timedelta, timezone

from sqlalchemy import func

from app.core.config import Settings, load_settings
from app.core.logging import log_exception, setup_logging
from app.core.retry import ExponentialBackoff
from app.core.runtime import RuntimeResources, bind_runtime, create_runtime_resources, get_runtime
from app.db.session import init_db
from app.db.models import CURRENT_RUNTIME_VERSION, CodeAgentTask, CodeAgentTaskEvent
from app.services.codeagent_audit_outbox import flush_audit_outbox
from app.services.codeagent_agent_runtime import AgentRunRequest, AgentRuntime
from app.services.codeagent_side_effects import reconcile_side_effects
from app.services.codeagent_dispatch_outbox import flush_task_dispatch_outbox
from app.services.codeagent_event_sink import DatabaseEventSink
from app.services.codeagent_context_trust import clear_context_trust_cache
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.persistence import (
    TaskStateConflict,
    clear_codeagent_task_next_retry_at_by_task_ids,
    create_message,
    get_task_by_id,
    list_overdue_retry_tasks,
    list_stale_running_tasks,
    utc_now,
    update_codeagent_task_failed,
    update_codeagent_task_retry_scheduled,
    update_codeagent_task_running,
    update_codeagent_task_success,
    update_codeagent_task_waiting_confirmation,
    renew_codeagent_task_lease, cancel_codeagent_task, TASK_TERMINAL_STATUSES,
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


logger = logging.getLogger(__name__)
NON_RETRYABLE_STOP_REASONS = frozenset(
    {
        "claim_without_observation",
        "conflict",
        "duplicate_tool_call",
        "invalid_arguments",
        "invalid_checkpoint",
        "invalid_model_output",
        "execution_claim_lost",
        "invalid_request",
        "max_turns",
        "model_failed",
        "permission_denied",
        "unsupported_runtime_version",
        "verification_failed",
    }
)


class TerminalWorkflowError(RuntimeError):
    """A governed terminal outcome that must not be retried or dead-lettered."""


def _handle_task_state_conflict(exc: TaskStateConflict) -> bool:
    log_exception(
        logger,
        event="worker_task_state_conflict",
        component="worker",
        error_code="TASK_STATE_CONFLICT",
        exception=exc,
        safe_fields={
            "task_id": exc.task_id,
            "operation": "process_queue_message",
            "attempt": exc.attempts,
            "retry_delay_ms": 0,
        },
        level=logging.WARNING,
    )
    return exc.current_status in {*TASK_TERMINAL_STATUSES, "waiting_confirmation"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CodeAgent async task worker")
    parser.add_argument("--once", action="store_true", help="Process one message then exit.")
    return parser.parse_args()


def _build_consumer_name() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


def _settings() -> Settings:
    return get_runtime().settings


def _worker_force_fail() -> bool:
    return os.getenv("CODEAGENT_WORKER_FORCE_FAIL", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _task_is_running_stale(task_updated_at) -> bool:
    if not task_updated_at:
        return True
    task_updated_at = task_updated_at.replace(tzinfo=task_updated_at.tzinfo or timezone.utc)
    return task_updated_at <= utc_now() - timedelta(
        seconds=_settings().codeagent_running_timeout_seconds
    )


def _lease_expired(task) -> bool:
    if task.lease_expires_at is None:
        return _task_is_running_stale(task.updated_at)
    from datetime import timezone
    expiry = task.lease_expires_at.replace(tzinfo=task.lease_expires_at.tzinfo or timezone.utc)
    return expiry <= utc_now()


class _TaskHeartbeat:
    """Renew only our live claim, with a separate session and bounded shutdown."""
    def __init__(self, task_id, claim_id):
        self.factory = get_runtime().session_factory
        self.task_id, self.claim_id = task_id, claim_id
        self.seconds = _settings().codeagent_running_timeout_seconds
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="codeagent-lease", daemon=True)

    def _run(self):
        while not self.stop.wait(max(0.1, min(30, self.seconds / 3))):
            try:
                with self.factory() as db:
                    if not renew_codeagent_task_lease(db, self.task_id, self.claim_id, self.seconds):
                        return
            except Exception:
                logger.warning("Task lease renewal failed", extra={"task_id": self.task_id})

    def close(self):
        self.stop.set()
        self.thread.join(timeout=1)


def _recover_stale_task(db, task, queue_message):
    from app.services.codeagent_execution_store import begin_write
    begin_write(db)
    task = db.query(CodeAgentTask).filter_by(id=task.id).populate_existing().with_for_update().one()
    if task.status != "running" or not _lease_expired(task):
        db.rollback()
        return False
    if task.cancel_requested_at is not None:
        cancel_codeagent_task(db, task, required_claim_id=task.execution_claim_id)
    else:
        _schedule_retry_or_dead_letter(db, task, queue_message,
            "Running task lease expired and was recovered.", required_claim_id=task.execution_claim_id)
    return True


def _recover_scheduled_retries() -> None:
    settings = _settings()
    due_task_ids = flush_due_codeagent_retries(settings=settings, limit=settings.codeagent_recovery_batch_size)
    if not due_task_ids:
        return
    db = get_runtime().session_factory()
    try:
        clear_codeagent_task_next_retry_at_by_task_ids(db, due_task_ids)
        logger.info("Dispatched scheduled retry tasks", extra={"count": len(due_task_ids)})
    finally:
        db.close()


def _recover_stale_tasks() -> None:
    settings = _settings()
    db = get_runtime().session_factory()
    try:
        stale_running = list_stale_running_tasks(
            db,
            settings.codeagent_running_timeout_seconds,
            settings.codeagent_recovery_batch_size,
        )
        for task in stale_running:
            _recover_stale_task(db, task, CodeAgentQueueMessage(message_id="recovery", task_id=task.id, source="recovery"))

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


def _schedule_retry_or_dead_letter(
    db,
    task,
    queue_message: CodeAgentQueueMessage,
    error_message: str,
    *,
    required_claim_id: str | None,
) -> None:
    settings = _settings()
    current_retry_count = int(task.retry_count or 0)
    if current_retry_count < settings.codeagent_max_retries:
        backoff_seconds = settings.codeagent_retry_backoff_seconds * (2**current_retry_count)
        update_codeagent_task_retry_scheduled(
            db,
            task,
            error_message,
            backoff_seconds,
            required_claim_id=required_claim_id,
        )
        try:
            schedule_codeagent_task_retry(task.id, settings=settings, delay_seconds=backoff_seconds)
        except Exception:
            logger.warning("Retry remains in durable dispatch outbox", extra={"task_id": task.id})
        return
    update_codeagent_task_failed(
        db,
        task,
        error_message,
        required_claim_id=required_claim_id,
        commit=False,
    )
    from app.services.codeagent_dispatch_outbox import stage_task_dispatch
    stage_task_dispatch(db, task, "dead_letter")
    db.commit()
    flush_task_dispatch_outbox(db, task_id=task.id,
        dead_letter_publisher=push_codeagent_task_to_dlq)


def _resolve_task_user_role(db, task) -> str:
    try:
        user = get_user_by_username(db, task.requested_by)
    except AttributeError:
        return "user"
    return user.role if user else "user"


def _event_sink_start_sequence(db, task) -> int:
    latest_sequence = (
        db.query(func.max(CodeAgentTaskEvent.sequence))
        .filter(CodeAgentTaskEvent.task_id == task.id)
        .scalar()
    )
    return int(latest_sequence or 0) + 1


def _require_live_execution_claim(db, task, required_claim_id):
    """Fence Worker writes while holding the task lock through their commit.

    Recovery deliberately does not use this guard: it owns the transition away
    from an expired claim after checking expiry under the same task lock.
    """
    if required_claim_id is None:
        return task  # Synchronous callers have no Worker lease to renew or fence.
    from app.services.codeagent_execution_store import begin_write, task_lease_expired
    begin_write(db)
    current = db.query(CodeAgentTask).filter_by(id=task.id).populate_existing().with_for_update().one_or_none()
    if (current is None or current.is_deleted or current.status != "running"
            or current.execution_claim_id != required_claim_id or task_lease_expired(current)):
        status = current.status if current is not None else None
        db.rollback()
        raise TaskStateConflict(task.id, attempts=1, current_status=status)
    return current


def _run_workflow_with_event_persistence(
    db,
    task,
    *,
    required_claim_id: str | None,
    runtime: AgentRuntime | None = None,
) -> dict[str, object]:
    terminal_result: dict[str, object] | None = None
    user_role = _resolve_task_user_role(db, task)
    active_runtime = runtime or AgentRuntime(gateway=ToolPolicyGateway(db=db))
    request = AgentRunRequest(
        task_id=task.id,
        session_id=task.session_id,
        tenant_id=getattr(task, "tenant_id", "default"),
        permission_tags=tuple(getattr(task, "permission_tags", None) or ["public"]),
        query=task.topic,
        requested_by=task.requested_by,
        user_role=user_role,
        agent_name=getattr(task, "agent_name", "general"),
        runtime_version=getattr(task, "runtime_version", CURRENT_RUNTIME_VERSION),
        execution_claim_id=required_claim_id,
    )
    sink = DatabaseEventSink(db, start_sequence=_event_sink_start_sequence(db, task))
    for event in active_runtime.run(request):
        if event.event == "cancelled":
            # The cancellation transition already committed its durable event.
            return dict(event.payload.get("result") or {}, stop_reason="cancelled")
        if event.persisted_id is None:
            _require_live_execution_claim(db, task, required_claim_id)
        if event.event == "failed":
            error_message = str(
                event.payload.get("error") or event.message or "CodeAgent workflow failed."
            )
            stop_reason = str(event.payload.get("stop_reason") or "failed")
            if stop_reason == "execution_claim_lost":
                db.rollback()
                db.refresh(task)
                raise TaskStateConflict(task.id, attempts=1, current_status=task.status)
            model_error = event.payload.get("model_error") or {}
            retryable = (stop_reason not in NON_RETRYABLE_STOP_REASONS
                and event.payload.get("retryable") is not False
                and not model_error.get("retry_budget_consumed", False))
            sink.persist(task, replace(event, event="attempt_failed", persisted_id=None,
                payload=dict(event.payload, retryable=retryable, attempt=int(task.retry_count or 0) + 1)), commit=False)
            if not retryable:
                raise TerminalWorkflowError(error_message)
            raise RuntimeError(error_message)
        sink.persist(task, event)
        if event.event in {"completed", "human_confirm_required", "manual_review", "cancelled"}:
            terminal_result = dict(event.payload.get("result") or {})
            terminal_result["stop_reason"] = str(
                event.payload.get("stop_reason") or event.event
            )
            if event.event == "human_confirm_required":
                db.refresh(task)
                if task.status != "waiting_confirmation":
                    update_codeagent_task_waiting_confirmation(
                        db,
                        task,
                        required_claim_id=required_claim_id,
                    )
    if terminal_result is None:
        raise RuntimeError("CodeAgent workflow finished without a terminal event.")
    return terminal_result


def process_queue_message(queue_message: CodeAgentQueueMessage) -> bool:
    settings = _settings()
    db = get_runtime().session_factory()
    execution_claim_id: str | None = None
    task = None
    heartbeat = None
    try:
        task = get_task_by_id(db, queue_message.task_id, include_deleted=True)
        if not task or task.is_deleted or task.status in TASK_TERMINAL_STATUSES:
            return True
        if task.cancel_requested_at is not None and task.status != "running":
            cancel_codeagent_task(db, task, required_claim_id=task.execution_claim_id)
            return True
        if task.status == "waiting_confirmation":
            return True

        if (task.status == "queued" and task.next_retry_at
                and task.next_retry_at.replace(tzinfo=task.next_retry_at.tzinfo or timezone.utc) > utc_now()):
            schedule_codeagent_task_retry(task.id, settings=settings,
                run_at_timestamp=task.next_retry_at.replace(tzinfo=task.next_retry_at.tzinfo or timezone.utc).timestamp())
            return True

        if task.status == "running":
            return _recover_stale_task(db, task, queue_message)

        candidate_claim_id = str(uuid.uuid4())
        update_codeagent_task_running(db, task, claim_id=candidate_claim_id)
        execution_claim_id = candidate_claim_id
        heartbeat = _TaskHeartbeat(task.id, candidate_claim_id)
        heartbeat.thread.start()
        if _worker_force_fail():
            raise RuntimeError("Forced worker failure.")

        result = _run_workflow_with_event_persistence(
            db,
            task,
            required_claim_id=execution_claim_id,
        )
        if result.get("stop_reason") in {"waiting_confirmation", "manual_review", "cancelled"}:
            return True
        db.refresh(task)
        if task.status == "completed":
            return True
        _require_live_execution_claim(db, task, execution_claim_id)
        update_codeagent_task_success(
            db,
            task,
            result.get("plan", []),
            result.get("findings", []),
            result.get("final_report", ""),
            required_claim_id=execution_claim_id,
        )
        create_message(db, task.session_id, "assistant", result.get("final_report", ""), task.requested_by)
        return True
    except TerminalWorkflowError as exc:
        task = get_task_by_id(db, queue_message.task_id, include_deleted=True)
        if task and not task.is_deleted and task.status not in TASK_TERMINAL_STATUSES:
            try:
                if task.cancel_requested_at is not None:
                    cancel_codeagent_task(db, task, required_claim_id=execution_claim_id)
                    return True
                _require_live_execution_claim(db, task, execution_claim_id)
                update_codeagent_task_failed(
                    db,
                    task,
                    str(exc),
                    required_claim_id=execution_claim_id,
                )
            except TaskStateConflict as state_exc:
                return _handle_task_state_conflict(state_exc)
        logger.info(
            "Worker recorded a governed terminal task outcome",
            extra={"task_id": queue_message.task_id},
        )
        return True
    except TaskStateConflict as exc:
        db.rollback()
        current = get_task_by_id(db, queue_message.task_id, include_deleted=True)
        if (current is not None and current.status == "running" and current.cancel_requested_at is not None
                and current.execution_claim_id == execution_claim_id):
            cancel_codeagent_task(db, current, required_claim_id=execution_claim_id)
            return True
        return _handle_task_state_conflict(exc)
    except Exception as exc:
        task = get_task_by_id(db, queue_message.task_id, include_deleted=True)
        if task and not task.is_deleted and task.status not in TASK_TERMINAL_STATUSES:
            try:
                if task.cancel_requested_at is not None:
                    cancel_codeagent_task(db, task, required_claim_id=execution_claim_id)
                    return True
                _require_live_execution_claim(db, task, execution_claim_id)
                _schedule_retry_or_dead_letter(
                    db,
                    task,
                    queue_message,
                    str(exc),
                    required_claim_id=execution_claim_id,
                )
            except TaskStateConflict as state_exc:
                return _handle_task_state_conflict(state_exc)
        logger.exception("Worker failed to process task", extra={"task_id": queue_message.task_id})
        return True
    finally:
        if heartbeat is not None:
            heartbeat.close()
        try:
            if task is not None and task.status in TASK_TERMINAL_STATUSES:
                clear_context_trust_cache(task.id)
        except Exception:
            logger.warning(
                "Context trust cache cleanup could not inspect terminal task state",
                extra={"task_id": queue_message.task_id},
            )
        db.close()


def _process_and_ack(queue_message: CodeAgentQueueMessage) -> None:
    if process_queue_message(queue_message):
        acknowledge_codeagent_task_message(queue_message.message_id, settings=_settings())


def _run_recovery_cycle() -> None:
    settings = _settings()
    _recover_scheduled_retries()
    _recover_stale_tasks()
    db = get_runtime().session_factory()
    try:
        reconcile_side_effects(db, limit=settings.codeagent_recovery_batch_size)
        flush_task_dispatch_outbox(db, limit=settings.codeagent_recovery_batch_size)
        published = flush_audit_outbox(db, batch_size=settings.codeagent_recovery_batch_size)
        if published:
            logger.info("Published tool audit outbox", extra={"count": published})
    finally:
        db.close()


def _consume_single_batch(consumer_name: str) -> bool:
    settings = _settings()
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


def run_worker_loop(
    consumer_name: str,
    consume_once: Callable[[str], object],
    sleep: Callable[[float], object],
    should_stop: Callable[[], bool],
) -> None:
    settings = _settings()
    retry_policy = ExponentialBackoff(
        base_seconds=settings.worker_error_backoff_initial_seconds,
        max_seconds=settings.worker_error_backoff_max_seconds,
        multiplier=settings.worker_error_backoff_multiplier,
        jitter_ratio=settings.worker_error_backoff_jitter_ratio,
        random_float=random.random,
    )
    consecutive_failures = 0
    while not should_stop():
        try:
            consume_once(consumer_name)
        except KeyboardInterrupt:
            return
        except Exception as exc:
            consecutive_failures += 1
            delay = retry_policy.delay_for_attempt(consecutive_failures)
            safe_fields: dict[str, object] = {
                "attempt": consecutive_failures,
                "retry_delay_ms": round(delay * 1000),
            }
            trace_id = getattr(exc, "trace_id", None)
            if trace_id:
                safe_fields["trace_id"] = trace_id
            log_exception(
                logger,
                event="worker_loop_error",
                component="worker",
                error_code="WORKER_LOOP_ERROR",
                exception=exc,
                safe_fields=safe_fields,
            )
            if should_stop():
                return
            try:
                sleep(delay)
            except KeyboardInterrupt:
                return
            if should_stop():
                return
        else:
            consecutive_failures = 0


def worker_main(
    settings: Settings | None = None,
    resources: RuntimeResources | None = None,
) -> None:
    args = parse_args()
    active_settings = resources.settings if resources is not None else settings or load_settings()
    setup_logging(active_settings.log_level)
    active_settings.validate_runtime_security()
    runtime = resources or create_runtime_resources(active_settings)
    try:
        with bind_runtime(runtime):
            if runtime.settings.should_auto_init_db:
                init_db()
            ensure_codeagent_consumer_group(settings=runtime.settings)
            consumer_name = _build_consumer_name()
            if args.once:
                _run_recovery_cycle()
                _consume_single_batch(consumer_name)
                return
            last_recovery_at = 0.0

            def consume_once(active_consumer_name: str) -> bool:
                nonlocal last_recovery_at
                now = time.monotonic()
                if now - last_recovery_at >= runtime.settings.codeagent_recovery_interval_seconds:
                    _run_recovery_cycle()
                    last_recovery_at = now
                return _consume_single_batch(active_consumer_name)

            run_worker_loop(
                consumer_name,
                consume_once=consume_once,
                sleep=time.sleep,
                should_stop=lambda: False,
            )
    finally:
        runtime.close()


def main() -> None:
    worker_main()


if __name__ == "__main__":
    main()
