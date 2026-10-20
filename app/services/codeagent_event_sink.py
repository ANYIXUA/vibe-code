from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.orm import Session

from app.db.models import CodeAgentTask, CodeAgentTaskEvent
from app.services.persistence import create_codeagent_task_event

if TYPE_CHECKING:
    from app.services.codeagent_agent_runtime import AgentEvent


class EventSink(Protocol):
    # 定义运行时事件写入接口，由具体接收器分配序号并保存事件。
    def persist(self, task: CodeAgentTask | None, event: "AgentEvent"): ...


class EventSequenceConflict(RuntimeError):
    pass


# 将运行时事件组装为带序号及当前时间的公开载荷。
def event_payload(event: "AgentEvent", *, sequence: int) -> dict[str, object]:
    return {
        "event": event.event,
        "sequence": sequence,
        "stage": event.stage,
        "message": event.message,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **dict(event.payload),
    }


# 提取可比较的事件内容，兼容运行时事件对象与已持久化字典。
def stable_event_payload(event: object) -> dict[str, object]:
    if hasattr(event, "event") and hasattr(event, "payload"):
        raw = {
            "event": getattr(event, "event"),
            "stage": getattr(event, "stage"),
            "message": getattr(event, "message"),
            **dict(getattr(event, "payload")),
        }
    else:
        raw = dict(event)  # type: ignore[arg-type]
    return _without_volatile_fields(raw)


# 递归移除序号、时间及耗时，使事件重放只比较稳定业务内容。
def _without_volatile_fields(value):
    if isinstance(value, dict):
        return {
            key: _without_volatile_fields(item)
            for key, item in value.items()
            if key not in {"sequence", "timestamp", "duration_ms"}
        }
    if isinstance(value, (list, tuple)):
        return [_without_volatile_fields(item) for item in value]
    return value


class InMemoryEventSink:
    # 初始化内存事件列表和从一开始递增的序号。
    def __init__(self) -> None:
        self._next_sequence = 1
        self.events: list[dict[str, object]] = []

    # 顺序分配事件序号并追加到内存，便于本地运行和测试观察。
    def persist(self, task: CodeAgentTask | None, event: "AgentEvent") -> dict[str, object]:
        payload = event_payload(event, sequence=self._next_sequence)
        self._next_sequence += 1
        self.events.append(payload)
        return payload


class DatabaseEventSink:
    """为每次运行分配稳定的事件序号，并幂等持久化。

    新接收器从序号一开始，使 Worker 崩溃后重放同一 Runtime 时
    能够复用已有的 ``(task_id, sequence)`` 记录。
    """

    # 配置起始序号，并初始化各任务的事件游标及受管事件标记。
    def __init__(self, db: Session, *, start_sequence: int = 1) -> None:
        if start_sequence < 1:
            raise ValueError("start_sequence must be at least 1")
        self.db = db
        self.start_sequence = start_sequence
        self._next_by_task: dict[str, int] = {}
        self._managed = False

    # 幂等保存任务事件并核对稳定内容，拒绝相同序号对应不同事件的重放。
    def persist(self, task: CodeAgentTask | None, event: "AgentEvent", *, commit: bool = True) -> CodeAgentTaskEvent:
        if task is None:
            raise ValueError("DatabaseEventSink requires a persisted task.")
        if event.persisted_id is not None:
            persisted = self.db.query(CodeAgentTaskEvent).filter_by(
                id=event.persisted_id, task_id=task.id, tenant_id=task.tenant_id,
            ).one()
            if stable_event_payload(persisted.payload) != stable_event_payload(event):
                raise EventSequenceConflict("Persisted execution event does not match its Runtime event")
            self._managed = True
            self._next_by_task[task.id] = max(self._next_by_task.get(task.id, self.start_sequence), persisted.sequence + 1)
            return persisted
        sequence = self._next_by_task.get(task.id, self.start_sequence)
        if self._managed:
            from sqlalchemy import func
            latest = self.db.query(func.max(CodeAgentTaskEvent.sequence)).filter_by(task_id=task.id).scalar()
            sequence = max(sequence, int(latest or 0) + 1)
        payload = event_payload(event, sequence=sequence)
        persisted = create_codeagent_task_event(self.db, task, payload, commit=commit)
        if stable_event_payload(persisted.payload) != stable_event_payload(payload):
            raise EventSequenceConflict(
                f"Task {task.id} sequence {sequence} was replayed with different event content."
            )
        self._next_by_task[task.id] = sequence + 1
        return persisted
