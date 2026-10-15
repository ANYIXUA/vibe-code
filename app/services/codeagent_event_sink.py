from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.orm import Session

from app.db.models import CodeAgentTask, CodeAgentTaskEvent
from app.services.persistence import create_codeagent_task_event

if TYPE_CHECKING:
    from app.services.codeagent_agent_runtime import AgentEvent


class EventSink(Protocol):
    def persist(self, task: CodeAgentTask | None, event: "AgentEvent"): ...


class EventSequenceConflict(RuntimeError):
    pass


def event_payload(event: "AgentEvent", *, sequence: int) -> dict[str, object]:
    return {
        "event": event.event,
        "sequence": sequence,
        "stage": event.stage,
        "message": event.message,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **dict(event.payload),
    }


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
    def __init__(self) -> None:
        self._next_sequence = 1
        self.events: list[dict[str, object]] = []

    def persist(self, task: CodeAgentTask | None, event: "AgentEvent") -> dict[str, object]:
        payload = event_payload(event, sequence=self._next_sequence)
        self._next_sequence += 1
        self.events.append(payload)
        return payload


class DatabaseEventSink:
    """Assign stable per-run sequences and persist them idempotently.

    A fresh sink starts at sequence one so replaying the same Runtime after a
    worker crash resolves to the existing ``(task_id, sequence)`` rows.
    """

    def __init__(self, db: Session, *, start_sequence: int = 1) -> None:
        if start_sequence < 1:
            raise ValueError("start_sequence must be at least 1")
        self.db = db
        self.start_sequence = start_sequence
        self._next_by_task: dict[str, int] = {}
        self._managed = False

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
