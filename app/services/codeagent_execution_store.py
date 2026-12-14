"""使用短事务持久化 AgentRuntime 快照和执行事实。"""
from __future__ import annotations

from copy import deepcopy
import math
import json
from datetime import datetime, timezone
from sqlalchemy import func

from sqlalchemy.orm import Session

from app.db.models import CodeAgentTask, CodeAgentTaskCheckpoint, CodeAgentTaskEvent, CodeAgentAuditOutbox, CodeAgentToolCall
from app.services.codeagent_tool_call_store import save_task_checkpoint
from app.services.codeagent_evidence import operation_target
from app.core.codeagent_limits import (
    MAX_CHECKPOINT_NEXT_TURN, MAX_CHECKPOINT_MESSAGES, MAX_TASK_TOKENS, MAX_AGENT_DEADLINE_SECONDS,
)


SNAPSHOT_VERSION = 1


class ExecutionCheckpointError(RuntimeError):
    # 保存可供运行时停止流程识别的检查点错误原因。
    def __init__(self, stop_reason: str):
        super().__init__(stop_reason)
        self.stop_reason = stop_reason


# 深拷贝请求身份字段并规范权限标签，作为检查点恢复的绑定依据。
def request_identity(request) -> dict[str, object]:
    identity = {
        name: deepcopy(getattr(request, name))
        for name in (
            "task_id", "session_id", "tenant_id", "query", "requested_by",
            "agent_name", "runtime_version",
        )
    }
    identity["permission_tags"] = sorted(request.permission_tags)

    skill = request.skill_snapshot
    if skill is not None:
        identity["skill"] = {
            key: skill[key]
            for key in ("name", "version", "sha256")
        }
    return identity


# 判断任务租约是否已经到期，兼容数据库返回的无时区时间。
def task_lease_expired(task) -> bool:
    expiry = task.lease_expires_at
    return expiry is not None and expiry.replace(tzinfo=expiry.tzinfo or timezone.utc) <= datetime.now(timezone.utc)


# 校验请求与持久化任务的归属及执行认领，写入前可加任务行锁。
def execution_task(db: Session, request, *, lock: bool = False) -> CodeAgentTask:
    query = db.query(CodeAgentTask).filter(
        CodeAgentTask.id == request.task_id, CodeAgentTask.tenant_id == request.tenant_id,
    ).populate_existing()
    if lock:
        query = query.with_for_update()
    task = query.one_or_none()
    if task is None or task.is_deleted:
        raise ExecutionCheckpointError("invalid_checkpoint")
    if (
        task.session_id != request.session_id
        or task.requested_by != request.requested_by
        or task.agent_name != request.agent_name
        or sorted(task.permission_tags or []) != sorted(request.permission_tags)
        or task.skill_snapshot != request.skill_snapshot
    ):
        raise ExecutionCheckpointError("invalid_checkpoint")
    if request.execution_claim_id is not None:
        if (task.execution_claim_id != request.execution_claim_id
                or task.status not in {"running", "completed"}
                or (task.status == "running" and task_lease_expired(task))):
            raise ExecutionCheckpointError("execution_claim_lost")
    elif task.execution_claim_id is not None:
        raise ExecutionCheckpointError("execution_claim_lost")
    return task


def task_constraints(db: Session, task: CodeAgentTask, request, state: dict | None) -> dict:
    """只沿当前用户有权读取的父任务链核对原文，禁止从摘要恢复指令。"""
    from app.services.codeagent_constraints import build_ledger, inherit_ledger, register_user_message, validate_ledger
    from app.services.codeagent_tool_call_store import get_latest_task_checkpoint
    from app.services.persistence import list_codeagent_task_ancestors

    if request.query != task.topic:
        raise ExecutionCheckpointError("invalid_checkpoint")
    branch = [*list_codeagent_task_ancestors(db, task), task]
    sources = {turn.id: turn.topic for turn in branch}
    unknown = bool(branch[0].parent_task_id or (
        len(branch) == 1 and state and state.get("conversation_history")))
    if state and "constraint_ledger" in state:
        ledger = state["constraint_ledger"]
        try:
            validate_ledger(ledger, sources)
            if unknown and not ledger["history_unknown"]:
                raise ValueError("Changed constraint provenance")
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ExecutionCheckpointError("invalid_checkpoint") from None
        return ledger
    if len(branch) > 1:
        parent = get_latest_task_checkpoint(db, branch[-2].id)
        if parent is not None and isinstance(parent.state, dict) and (
                "constraint_ledger" in parent.state or parent.state.get("constraints_enabled")):
            if (parent.tenant_id != task.tenant_id or set(parent.permission_tags) != set(task.permission_tags)
                    or parent.state.get("constraints_enabled") is False):
                raise ExecutionCheckpointError("invalid_checkpoint")
            try:
                previous = parent.state["constraint_ledger"]
                validate_ledger(previous, {turn.id: turn.topic for turn in branch[:-1]})
            except (KeyError, TypeError, AttributeError, ValueError):
                raise ExecutionCheckpointError("invalid_checkpoint") from None
            ledger = inherit_ledger(previous)
            ledger["history_unknown"] |= unknown
            register_user_message(ledger, task_id=task.id, message_id=task.id, text=task.topic)
            return ledger
    ledger = build_ledger(sources)
    ledger["history_unknown"] = unknown
    return ledger


# 恢复最新快照前核验版本、身份、预算、决策及工具账本的一致性。
def load_runtime_checkpoint(db: Session, request) -> dict[str, object] | None:
    task = execution_task(db, request)
    checkpoint = db.query(CodeAgentTaskCheckpoint).filter(
        CodeAgentTaskCheckpoint.task_id == request.task_id,
        CodeAgentTaskCheckpoint.tenant_id == request.tenant_id,
    ).order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    if checkpoint is None:
        return None
    state = deepcopy(checkpoint.state)
    # 只有没有存档才可新建执行；已有的旧格式或损坏存档必须停止恢复。
    if (not isinstance(state, dict) or state.get("snapshot_version") != SNAPSHOT_VERSION
            or state.get("identity") != request_identity(request)):
        raise ExecutionCheckpointError("invalid_checkpoint")
    turn = state.get("next_turn")
    elapsed = state.get("elapsed_seconds")
    if (type(turn) is not int or not 1 <= turn <= MAX_CHECKPOINT_NEXT_TURN or isinstance(elapsed, bool)
            or not isinstance(elapsed, (int, float)) or not math.isfinite(elapsed) or elapsed < 0
            or any(not isinstance(state.get(key), list) for key in
                   ("messages", "dynamic_observations", "dynamic_decisions"))
            or not isinstance(state.get("pending_decision"), (dict, type(None)))):
        raise ExecutionCheckpointError("invalid_checkpoint")
    if "constraint_ledger" in state:
        ledger = task_constraints(db, task, request, state)
        soft_ids = {entry["constraint_id"] for entry in ledger["entries"]
                    if entry["status"] == "active" and entry["hardness"] == "soft"}
        omitted = state.get("omitted_soft_constraint_ids", [])
        if (not isinstance(omitted, list) or any(not isinstance(key, str) or key not in soft_ids for key in omitted)
                or len(omitted) != len(set(omitted))):
            raise ExecutionCheckpointError("invalid_checkpoint")
        refs = state.get("long_term_memory_refs", [])
        if (state.get("constraints_enabled", True) is not True
                or type(state.get("memory_snapshot_version", 1)) is not int or state.get("memory_snapshot_version", 1) != 1
                or not isinstance(state.get("memory_provider"), (str, type(None)))
                or not isinstance(refs, list) or len(refs) > 32
                or any(not isinstance(ref, str) or not ref or len(ref) > 128 for ref in refs)
                or len(set(refs)) != len(refs)):
            raise ExecutionCheckpointError("invalid_checkpoint")
    elif "constraints_enabled" in state and state["constraints_enabled"] is not False:
        raise ExecutionCheckpointError("invalid_checkpoint")
    if "entity_memories" in state:
        from pydantic import TypeAdapter, ValidationError
        from app.services.codeagent_entity_memory import EntityMemoryEntry
        try:
            state["entity_memories"] = TypeAdapter(list[EntityMemoryEntry]).validate_python(state["entity_memories"])
            if len(state["entity_memories"]) > 5 or type(state.get("entity_memory_initialized")) is not bool:
                raise ValueError("Invalid entity memory snapshot")
        except (ValidationError, ValueError):
            raise ExecutionCheckpointError("invalid_checkpoint") from None
    history = state.get("conversation_history", [])
    if (not isinstance(history, list)
            or any(not isinstance(turn, dict) or set(turn) != {"question", "answer"}
                   or not all(isinstance(value, str) for value in turn.values()) for turn in history)):
        raise ExecutionCheckpointError("invalid_checkpoint")
    if "context_budget_tokens" in state and not valid_context_budget(state["context_budget_tokens"]):
        raise ExecutionCheckpointError("invalid_checkpoint")
    policy = state.get('loop_policy')
    if policy is not None:
        from app.services.codeagent_loop_budget import LoopPolicy
        try:
            LoopPolicy(**policy['turns'])
            if (set(policy) != {'turns', 'deadline_seconds', 'task_token_budget', 'task_cost_budget'}
                    or type(policy['task_token_budget']) is not int or not 1 <= policy['task_token_budget'] <= MAX_TASK_TOKENS
                    or any(type(policy[key]) not in (int, float) or not math.isfinite(policy[key])
                           for key in ('deadline_seconds', 'task_cost_budget'))
                    or not 0 < policy['deadline_seconds'] <= MAX_AGENT_DEADLINE_SECONDS or policy['task_cost_budget'] < 0):
                raise ValueError('Invalid budget')
        except (ValueError, TypeError, KeyError):
            raise ExecutionCheckpointError('invalid_checkpoint') from None
    from app.services.model_gateway import ModelGateway, ModelGatewayError
    pending = state.get("pending_decision")
    if pending is not None:
        try:
            ModelGateway._parse_agent_decision({"content": json.dumps(pending, allow_nan=False)})
        except (ValueError, TypeError, ModelGatewayError):
            raise ExecutionCheckpointError("invalid_checkpoint") from None
    pending_call_id = state.get("pending_ledger_call_id")
    if pending_call_id is not None:
        call = db.query(CodeAgentToolCall).filter_by(task_id=request.task_id, tenant_id=request.tenant_id,
            tool_call_id=pending_call_id).one_or_none()
        tool = (pending or {}).get("tool_call") or {}
        if (call is None or call.tool_name != tool.get("name")
                or call.normalized_arguments != tool.get("arguments")):
            raise ExecutionCheckpointError("invalid_checkpoint")
    if (len(state["messages"]) > MAX_CHECKPOINT_MESSAGES or any(not isinstance(message, dict)
            or message.get("role") not in {"system", "user", "assistant", "tool"}
            for message in state["messages"])):
        raise ExecutionCheckpointError("invalid_checkpoint")
    for index, observation in enumerate(state["dynamic_observations"]):
        if not isinstance(observation, dict):
            raise ExecutionCheckpointError("invalid_checkpoint")
        ledger = db.query(CodeAgentToolCall).filter_by(task_id=request.task_id, tenant_id=request.tenant_id,
            tool_call_id=observation.get("tool_call_id")).one_or_none()
        if ledger is None or ledger.tool_name != observation.get("tool_name"):
            raise ExecutionCheckpointError("invalid_checkpoint")
        observation.pop("operation_target", None)
        target = operation_target(ledger.tool_name, ledger.normalized_arguments or {})
        if target:
            observation["operation_target"] = target
        parked = (pending is not None and index == len(state["dynamic_observations"]) - 1
                  and observation.get("status") in {"waiting_confirmation", "manual_review"})
        if not parked and (observation.get("result") != (ledger.result_summary or {})
                           or observation.get("trust") != ledger.result_trust):
            raise ExecutionCheckpointError("invalid_checkpoint")
        # 结果正文相同也不能把失败或拒绝改成执行成功；执行声明以账本为准。
        observed_status = observation.get("status")
        if not parked and (
            (observed_status in {"success", "succeeded"} and ledger.status != "succeeded")
            or (observed_status == "failed" and ledger.status != "failed")
        ):
            raise ExecutionCheckpointError("invalid_checkpoint")
    return state


def valid_context_budget(value: object) -> bool:
    return type(value) is int and value > 0


# 在任务锁与有效执行认领下追加快照版本，可加入调用方事务。
def save_runtime_checkpoint(db: Session, request, state: dict[str, object], *,
                            pending_tool_call_id: str | None = None,
                            commit: bool = True) -> CodeAgentTaskCheckpoint:
    try:
        task = execution_task(db, request, lock=True)
        latest = db.query(CodeAgentTaskCheckpoint).filter(
            CodeAgentTaskCheckpoint.task_id == task.id,
        ).order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
        snapshot = deepcopy(state)
        snapshot.update(snapshot_version=SNAPSHOT_VERSION, identity=request_identity(request))
        # 快照版本与任务认领在同一锁定事务内验证，防止旧 Worker 覆盖新执行状态。
        checkpoint = save_task_checkpoint(
            db, task.id, 1 if latest is None else latest.checkpoint_version + 1,
            snapshot, pending_tool_call_id, commit=False,
        )
        if commit:
            db.commit()
        return checkpoint
    except Exception:
        if commit:
            db.rollback()
        raise


# 在任务锁内分配公开事件序号，并与审计意图一起暂存到外层事务。
def append_execution_event(db: Session, task: CodeAgentTask, event: str, stage: str,
                           message: str, payload: dict[str, object] | None = None) -> CodeAgentTaskEvent:
    """在调用方事务中暂存公开事件及其审计意图。"""
    db.query(CodeAgentTask).filter_by(id=task.id, tenant_id=task.tenant_id).with_for_update().one()
    db.flush()
    sequence = int(db.query(func.max(CodeAgentTaskEvent.sequence)).filter_by(task_id=task.id).scalar() or 0) + 1
    now = datetime.now(timezone.utc)
    content = {"event": event, "stage": stage, "message": message, "sequence": sequence,
               "timestamp": now.isoformat(), **deepcopy(payload or {})}
    record = CodeAgentTaskEvent(task_id=task.id, session_id=task.session_id,
        requested_by=task.requested_by, tenant_id=task.tenant_id,
        permission_tags=list(task.permission_tags or []), sequence=sequence,
        event=event, stage=stage, message=message, payload=content)
    db.add(record)
    db.add(CodeAgentAuditOutbox(tenant_id=task.tenant_id,
        permission_tags=list(task.permission_tags or []), aggregate_type="task", aggregate_id=task.id,
        event_type=event, payload={"requested_by": task.requested_by, "tool_name": "agent_runtime",
            "action": event, "risk_level": "low", "status": task.status,
            "task_id": task.id, "session_id": task.session_id,
            "input_summary": {}, "output_summary": {"event": event}}))
    db.flush()
    return record
