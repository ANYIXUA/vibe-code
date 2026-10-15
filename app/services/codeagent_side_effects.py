"""Durable effect ownership and lookup-only reconciliation; no sending retries."""
from __future__ import annotations

from copy import deepcopy
from contextvars import copy_context
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread
from typing import Callable

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.runtime import get_runtime
from app.core.observability import record_mcp_result_truncation
from app.db.models import CodeAgentTask, CodeAgentToolCall, CodeAgentSideEffectReceipt
from app.services.codeagent_execution_store import begin_write, append_execution_event
from app.services.codeagent_mcp_tools import MCPToolResult, bound_mcp_result_payload, get_mcp_tool_definition
from app.services.codeagent_tool_call_store import transition_tool_call
from app.services.codeagent_trusted_data import classify_tool_result
from app.services.persistence import transition_codeagent_task
from app.services.policy_availability import PolicyUnavailableError


@dataclass(frozen=True)
class SideEffectAdapter:
    """Server-owned provider boundary.

    A lookup returns MCPToolResult(success, ...) for a confirmed effect or
    MCPToolResult(failed, {"error_code": "definite_failure", ...}) only when
    the provider definitively established failure for this business key.
    All other failures remain unknown. A retry_safe payload never authorizes
    another send; known failed receipts are replayed as failed observations.
    """
    key_builder: Callable
    lookup: Callable | None = None
    lookup_timeout_seconds: float = 5.0
    send: Callable | None = None
    send_timeout_seconds: float = 20.0

    def __post_init__(self):
        if not callable(self.key_builder) or not 0 < self.lookup_timeout_seconds <= 60:
            raise ValueError("Invalid side-effect adapter")
        if self.lookup is not None and not callable(self.lookup):
            raise ValueError("Lookup must be callable")
        if self.send is not None and not callable(self.send):
            raise ValueError("Send must be callable")
        if not 0 < self.send_timeout_seconds <= 300:
            raise ValueError("Invalid send timeout")


class SideEffectKeyConflict(ValueError):
    pass


def default_side_effect_adapters(db: Session) -> dict[str, SideEffectAdapter]:
    def sandbox_key(request, task):
        # Default sandbox operations are task-scoped: a later task sharing the
        # workspace may intentionally repeat the same patch. Cross-task business
        # idempotency requires a server-side domain adapter with an operation ID.
        # Worker claims and tool-call IDs never enter this stable operation key.
        generation = ""
        if request.tool_name in {"run_test", "run_build"}:
            patches = db.query(CodeAgentSideEffectReceipt.operation_key).join(
                CodeAgentToolCall, CodeAgentToolCall.id == CodeAgentSideEffectReceipt.source_tool_call_id,
            ).join(
                CodeAgentTask, CodeAgentTask.id == CodeAgentToolCall.task_id,
            ).filter(CodeAgentTask.tenant_id == task.tenant_id,
                CodeAgentTask.sandbox_binding_id == task.sandbox_binding_id,
                CodeAgentSideEffectReceipt.tenant_id == task.tenant_id,
                CodeAgentSideEffectReceipt.tool_name == "apply_patch",
                CodeAgentSideEffectReceipt.status == "succeeded",
            ).order_by(CodeAgentSideEffectReceipt.created_at, CodeAgentSideEffectReceipt.id).all()
            generation = ":".join(row[0] for row in patches)
        encoded = json.dumps(request.arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(f"{generation}:{encoded}".encode()).hexdigest()
        return f"workspace:{task.sandbox_binding_id}:task:{task.id}:{request.tool_name}:{digest}"
    return {name: SideEffectAdapter(sandbox_key) for name in ("apply_patch", "run_test", "run_build")}


def claim_side_effect(db, request, ledger, adapter):
    begin_write(db)
    task = db.query(CodeAgentTask).filter_by(id=ledger.task_id, tenant_id=ledger.tenant_id).with_for_update().one()
    key = adapter.key_builder(request, task)
    if not isinstance(key, str) or not key.strip() or len(key) > 255:
        raise SideEffectKeyConflict("Invalid business operation key")
    query = db.query(CodeAgentSideEffectReceipt).filter_by(
        tenant_id=ledger.tenant_id, tool_name=ledger.tool_name, operation_key=key,
    )
    receipt = query.with_for_update().one_or_none()
    owned = False
    if receipt is None:
        receipt = CodeAgentSideEffectReceipt(tenant_id=ledger.tenant_id, tool_name=ledger.tool_name,
            operation_key=key, arguments_hash=ledger.arguments_hash, source_tool_call_id=ledger.id,
            status="executing", result={})
        try:
            with db.begin_nested():
                db.add(receipt)
                db.flush()
            owned = True
        except IntegrityError:
            receipt = query.with_for_update().one()
    if receipt.arguments_hash != ledger.arguments_hash:
        raise SideEffectKeyConflict("Business operation key has different arguments")
    ledger.side_effect_key = key
    db.flush()
    return receipt, owned


def finish_side_effect(db, receipt, ledger, *, status, result, trust=None, error=None):
    locked = db.query(CodeAgentSideEffectReceipt).filter_by(id=receipt.id).with_for_update().one()
    if locked.source_tool_call_id != ledger.id:
        raise SideEffectKeyConflict("Execution does not own this receipt")
    if locked.status == "succeeded":
        return
    locked.status, locked.result = status, deepcopy(result)
    locked.result_trust, locked.error_message = trust, error
    locked.updated_at = datetime.now(timezone.utc)
    db.flush()


_EXPECTED_TASK_CLAIM_UNSET = object()


def pause_for_manual_review(db, ledger, reason="side_effect_outcome_unknown", *, emit_event=True,
                            expected_task_claim_id=_EXPECTED_TASK_CLAIM_UNSET):
    task = db.query(CodeAgentTask).filter_by(id=ledger.task_id, tenant_id=ledger.tenant_id).populate_existing().with_for_update().one()
    if task.cancel_requested_at is not None:
        return task
    if (expected_task_claim_id is not _EXPECTED_TASK_CLAIM_UNSET
            and task.execution_claim_id != expected_task_claim_id):
        return task
    if task.status in {"running", "queued"}:
        task = transition_codeagent_task(db, task.id, expected_version=task.state_version,
            expected_claim_id=task.execution_claim_id, allowed_statuses={"running", "queued"},
            next_status="waiting_confirmation", updates={"execution_claim_id": None,
                "last_error": "manual_review: tool outcome requires provider lookup", "next_retry_at": None},
            commit=False, max_attempts=1)
        if emit_event:
            append_execution_event(db, task, "manual_review", "reconciliation",
                "Tool outcome is unknown; provider lookup or manual review is required.",
                {"tool_call_id": ledger.tool_call_id, "tool_name": ledger.tool_name, "reason": reason})
    return task


_LOOKUP_SLOTS = BoundedSemaphore(8)
_SEND_SLOTS = BoundedSemaphore(8)


def invoke_side_effect(adapter, name, arguments, context, key):
    """Send an already claimed operation with its server-derived business key."""
    if not _SEND_SLOTS.acquire(blocking=False):
        raise TimeoutError("Provider executor is busy")
    outcome = Queue(maxsize=1)
    def invoke():
        try:
            outcome.put((True, adapter.send(name, arguments, context, key)))
        except BaseException as exc:
            outcome.put((False, exc))
        finally:
            _SEND_SLOTS.release()
    Thread(target=copy_context().run, args=(invoke,), daemon=True, name="effect-send").start()
    try:
        succeeded, result = outcome.get(timeout=adapter.send_timeout_seconds)
    except Empty:
        raise TimeoutError("Provider outcome is unknown") from None
    if not succeeded:
        raise result
    return result


def _lookup(adapter, key, context):
    if adapter.lookup is None or not _LOOKUP_SLOTS.acquire(blocking=False):
        return None
    outcome = Queue(maxsize=1)
    def invoke():
        try:
            outcome.put(adapter.lookup(key, context))
        except Exception:
            outcome.put(None)
        finally:
            _LOOKUP_SLOTS.release()
    Thread(target=invoke, daemon=True, name="effect-lookup").start()
    try:
        return outcome.get(timeout=adapter.lookup_timeout_seconds)
    except Empty:
        return None


def _normalize_lookup_result(answer, tool, arguments):
    if (not isinstance(answer, MCPToolResult) or answer.tool_name != tool
            or not isinstance(answer.result, dict) or not answer.result):
        return None
    if answer.status == "success":
        status = "succeeded"
    elif answer.status == "failed" and answer.result.get("error_code") == "definite_failure":
        status = "failed"
    else:
        return None
    try:
        json.dumps(answer.result, allow_nan=False)
        settings = get_runtime().settings
        definition = get_mcp_tool_definition(tool)
        limit = min(settings.codeagent_mcp_max_result_bytes,
                    definition.max_result_bytes if definition else settings.codeagent_mcp_max_result_bytes)
        result = bound_mcp_result_payload(answer.result, max_bytes=limit)
        trust = (classify_tool_result(tool, arguments, result).result_trust
                 if settings.codeagent_context_trust_enabled else None)
    except (TypeError, ValueError, RecursionError, PolicyUnavailableError):
        return None
    if result.get("result_truncated") is True and answer.result.get("result_truncated") is not True:
        record_mcp_result_truncation(tool)
    if trust == "blocked":
        result = {"status": "blocked", "summary": "Tool result was blocked by the trusted-data policy."}
    error = "Provider lookup confirmed a definite failure." if status == "failed" else None
    return status, result, trust, error


def _lock_reconciliation_scope(db, rid, tenant, tool, key, source_task_id, *, include_known=False):
    """Use the gateway's task -> receipt -> call order, including cross-task replays."""
    for _ in range(3):
        begin_write(db)
        statuses = {"executing", "outcome_unknown"} | ({"succeeded", "failed"} if include_known else set())
        query = db.query(CodeAgentToolCall).filter_by(tenant_id=tenant, tool_name=tool,
            side_effect_key=key).filter(CodeAgentToolCall.status.in_(statuses))
        task_ids = {row[0] for row in query.with_entities(CodeAgentToolCall.task_id)} | {source_task_id}
        tasks = {task.id: task for task in db.query(CodeAgentTask).filter(
            CodeAgentTask.tenant_id == tenant, CodeAgentTask.id.in_(task_ids),
        ).order_by(CodeAgentTask.id).populate_existing().with_for_update().all()}
        receipt = db.query(CodeAgentSideEffectReceipt).filter_by(id=rid, tenant_id=tenant).populate_existing().with_for_update().one_or_none()
        # A replay can join this receipt while the first task set is being locked.
        # Restart instead of taking another task lock while holding the receipt.
        current_ids = {row[0] for row in query.with_entities(CodeAgentToolCall.task_id)} | {source_task_id}
        if current_ids != task_ids:
            db.rollback()
            continue
        if set(tasks) != task_ids:
            return None, {}, []
        calls = query.order_by(CodeAgentToolCall.task_id, CodeAgentToolCall.id).populate_existing().with_for_update().all()
        return receipt, tasks, calls
    return None, {}, []


def _resume_known_effects(db, *, limit):
    """Late senders record facts only; a recovery cycle owns the continuation."""
    rows = db.query(CodeAgentSideEffectReceipt.id, CodeAgentSideEffectReceipt.tenant_id,
        CodeAgentSideEffectReceipt.tool_name, CodeAgentSideEffectReceipt.operation_key,
        CodeAgentSideEffectReceipt.source_tool_call_id).join(CodeAgentToolCall,
            (CodeAgentToolCall.tenant_id == CodeAgentSideEffectReceipt.tenant_id)
            & (CodeAgentToolCall.tool_name == CodeAgentSideEffectReceipt.tool_name)
            & (CodeAgentToolCall.side_effect_key == CodeAgentSideEffectReceipt.operation_key),
        ).join(CodeAgentTask, CodeAgentTask.id == CodeAgentToolCall.task_id).filter(
            CodeAgentSideEffectReceipt.status.in_({"succeeded", "failed"}),
            CodeAgentTask.status == "waiting_confirmation", CodeAgentTask.is_deleted.is_(False),
            CodeAgentTask.last_error.startswith("manual_review:"),
        ).distinct().limit(limit).all()
    db.rollback()
    repaired = 0
    for rid, tenant, tool, key, source_id in rows:
        try:
            source = db.query(CodeAgentToolCall).filter_by(id=source_id, tenant_id=tenant).one_or_none()
            if source is None:
                db.rollback()
                continue
            source_task_id = source.task_id
            db.rollback()
            receipt, tasks, calls = _lock_reconciliation_scope(db, rid, tenant, tool, key,
                source_task_id, include_known=True)
            source = next((call for call in calls if call.id == source_id), None)
            if (receipt is None or receipt.status not in {"succeeded", "failed"}
                    or receipt.source_tool_call_id != source_id or receipt.tool_name != tool
                    or receipt.operation_key != key or source is None
                    or source.status != receipt.status or source.arguments_hash != receipt.arguments_hash
                    or any(call.arguments_hash != receipt.arguments_hash for call in calls)):
                db.rollback()
                continue
            advanced = False
            for call in calls:
                task = tasks[call.task_id]
                parked = (not task.is_deleted and task.status == "waiting_confirmation"
                          and task.cancel_requested_at is None and task.execution_claim_id is None
                          and (task.last_error or "").startswith("manual_review:"))
                pending = call.status in {"executing", "outcome_unknown"}
                if task.is_deleted or not (parked or pending):
                    continue
                if pending:
                    call = transition_tool_call(db, tenant_id=tenant, task_id=call.task_id,
                        tool_call_id=call.tool_call_id, expected_status=call.status,
                        expected_claim_id=call.execution_claim_id, next_status=receipt.status,
                        result_summary=deepcopy(receipt.result), result_trust=receipt.result_trust,
                        error_message=receipt.error_message, commit=False, max_attempts=1)
                append_execution_event(db, task, "tool_reconciled", "reconciliation",
                    "The persisted provider outcome is ready for continuation.",
                    {"tool_call_id": call.tool_call_id, "outcome": receipt.status})
                if parked:
                    transition_codeagent_task(db, task.id, expected_version=task.state_version,
                        expected_claim_id=None, allowed_statuses={"waiting_confirmation"}, next_status="queued",
                        updates={"last_error": None, "next_retry_at": datetime.now(timezone.utc),
                                 "execution_claim_id": None}, commit=False, max_attempts=1)
                    advanced = True
            db.commit()
            repaired += int(advanced)
        except Exception:
            db.rollback()
            raise
    return repaired


def reconcile_side_effects(db: Session, *, adapters=None, limit=100, stale_seconds=300):
    if limit < 1 or stale_seconds < 0:
        raise ValueError("Invalid reconciliation bounds")
    adapters = default_side_effect_adapters(db) if adapters is None else adapters
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=stale_seconds)
    candidates = db.query(CodeAgentSideEffectReceipt).filter(
        (CodeAgentSideEffectReceipt.status == "outcome_unknown") |
        ((CodeAgentSideEffectReceipt.status == "executing") & (CodeAgentSideEffectReceipt.updated_at <= cutoff)),
    ).order_by(CodeAgentSideEffectReceipt.updated_at, CodeAgentSideEffectReceipt.id).limit(limit).all()
    snapshots = [(row.id, row.tenant_id, row.tool_name, row.operation_key, row.arguments_hash,
                  row.source_tool_call_id) for row in candidates]
    db.rollback()
    counts = dict(repaired=0, manual_review=0, skipped=0)
    for rid, tenant, tool, key, arguments_hash, source_id in snapshots:
        source = db.query(CodeAgentToolCall).filter_by(id=source_id, tenant_id=tenant).one_or_none()
        task = db.query(CodeAgentTask).filter_by(id=source.task_id, tenant_id=tenant).one_or_none() if source else None
        if source is None or task is None or task.is_deleted:
            db.rollback()
            counts["skipped"] += 1
            continue
        from app.services.codeagent_tool_gateway import ToolCallContext
        context = ToolCallContext(task.id, task.session_id, tenant, tuple(task.permission_tags),
                                  task.requested_by, "user", task.agent_name)
        source_task_id = task.id
        source_arguments = deepcopy(source.normalized_arguments)
        db.rollback()
        adapter = adapters.get(tool)
        answer = _lookup(adapter, key, context) if adapter is not None else None
        normalized = _normalize_lookup_result(answer, tool, source_arguments)
        try:
            receipt, tasks, calls = _lock_reconciliation_scope(db, rid, tenant, tool, key, source_task_id)
            source = next((call for call in calls if call.id == source_id), None)
            if (receipt is None or receipt.status not in {"executing", "outcome_unknown"}
                    or receipt.arguments_hash != arguments_hash or receipt.source_tool_call_id != source_id
                    or receipt.tool_name != tool or receipt.operation_key != key
                    or (receipt.status == "executing" and receipt.updated_at.replace(
                        tzinfo=receipt.updated_at.tzinfo or timezone.utc) > cutoff)
                    or source is None or source.task_id != source_task_id
                    or source.normalized_arguments != source_arguments
                    or any(call.arguments_hash != arguments_hash for call in calls)):
                db.rollback()
                counts["skipped"] += 1
                continue
            if normalized is None:
                receipt.status = "outcome_unknown"
                receipt.updated_at = now
                db.flush()
                for call in calls:
                    if not tasks[call.task_id].is_deleted:
                        pause_for_manual_review(db, call, "provider_lookup_unavailable",
                            expected_task_claim_id=call.task_execution_claim_id)
                db.commit()
                counts["manual_review"] += 1
                continue
            status, result, trust, error = normalized
            receipt.status, receipt.result, receipt.error_message = status, deepcopy(result), error
            receipt.result_trust = trust
            receipt.updated_at = now
            db.flush()  # CAS helpers refresh the identity map; staged receipt facts must survive.
            for call in calls:
                call = transition_tool_call(db, tenant_id=tenant, task_id=call.task_id,
                    tool_call_id=call.tool_call_id, expected_status=call.status,
                    expected_claim_id=call.execution_claim_id, next_status=status,
                    result_summary=deepcopy(result), result_trust=trust, error_message=error,
                    commit=False, max_attempts=1)
                task = tasks[call.task_id]
                append_execution_event(db, task, "tool_reconciled", "reconciliation",
                    "Provider lookup confirmed the persisted tool result.",
                    {"tool_call_id": call.tool_call_id, "outcome": status})
                if (not task.is_deleted and task.status == "waiting_confirmation"
                        and task.cancel_requested_at is None and task.execution_claim_id is None
                        and (task.last_error or "").startswith("manual_review:")):
                    task = transition_codeagent_task(db, task.id, expected_version=task.state_version,
                        expected_claim_id=None, allowed_statuses={"waiting_confirmation"}, next_status="queued",
                        updates={"last_error": None, "next_retry_at": now, "execution_claim_id": None},
                        commit=False, max_attempts=1)
            db.commit()
            counts["repaired"] += 1
        except Exception:
            db.rollback()
            raise
    counts["repaired"] += _resume_known_effects(db, limit=limit)
    return counts
