from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from threading import RLock

from sqlalchemy.orm import Session

from app.db.models import CodeAgentToolCall


@dataclass(frozen=True)
class ContextTrustState:
    context_is_trusted: bool
    boundary_tool_call_id: str | None
    boundary_tool_name: str | None
    ledger_updated_at: datetime | None


_TRUSTED_STATE = ContextTrustState(
    context_is_trusted=True,
    boundary_tool_call_id=None,
    boundary_tool_name=None,
    ledger_updated_at=None,
)
_lock = RLock()
_cache: dict[
    tuple[int, str],
    tuple[tuple[tuple[object, ...], ...], ContextTrustState],
] = {}


# 用数据库绑定对象和任务标识隔离可信度缓存。
def _cache_key(db: Session, task_id: str) -> tuple[int, str]:
    return id(db.get_bind()), task_id


# 在进程锁内清除指定任务或全部任务的可信度缓存。
def clear_context_trust_cache(task_id: str | None = None) -> None:
    with _lock:
        if task_id is None:
            _cache.clear()
            return
        for key in [key for key in _cache if key[1] == task_id]:
            _cache.pop(key, None)


# 依据成功调用账本定位最早的不可信边界，并用行签名复用计算结果。
def evaluate_context_trust(
    db: Session,
    task_id: str,
    *,
    enabled: bool = True,
) -> ContextTrustState:
    if not enabled:
        return _TRUSTED_STATE

    rows = (
        db.query(
            CodeAgentToolCall.id,
            CodeAgentToolCall.tool_call_id,
            CodeAgentToolCall.tool_name,
            CodeAgentToolCall.result_trust,
            CodeAgentToolCall.created_at,
            CodeAgentToolCall.updated_at,
        )
        .filter(
            CodeAgentToolCall.task_id == task_id,
            CodeAgentToolCall.status == "succeeded",
        )
        .order_by(CodeAgentToolCall.created_at.asc(), CodeAgentToolCall.id.asc())
        .all()
    )
    signature = tuple(
        (
            row.id,
            row.tool_call_id,
            row.tool_name,
            row.result_trust,
            row.created_at,
            row.updated_at,
        )
        for row in rows
    )
    key = _cache_key(db, task_id)
    with _lock:
        cached = _cache.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]

    boundary = next(
        (
            row
            for row in rows
            if row.result_trust in {"untrusted", "blocked"}
        ),
        None,
    )
    updated_values = [row.updated_at for row in rows if row.updated_at is not None]
    state = ContextTrustState(
        context_is_trusted=boundary is None,
        boundary_tool_call_id=(None if boundary is None else str(boundary.tool_call_id)),
        boundary_tool_name=(None if boundary is None else str(boundary.tool_name)),
        ledger_updated_at=max(updated_values) if updated_values else None,
    )
    with _lock:
        _cache[key] = (signature, state)
    return state
