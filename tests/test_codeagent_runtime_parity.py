from __future__ import annotations

import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

from app.db.models import CodeAgentTaskEvent
from app.services.codeagent_event_sink import stable_event_payload
from app.workers.codeagent_worker import _run_workflow_with_event_persistence

from test_codeagent_agent_runtime import _runtime_context


def test_sync_and_worker_use_identical_runtime_events() -> None:
    db, task, request, runtime = _runtime_context("SSE progress events executor evidence")
    sync_events = [stable_event_payload(event) for event in runtime.run(request)]

    # Parity compares fresh executions; repeating this task now replays its
    # terminal checkpoint rather than rerunning the model.
    db, task, request, runtime = _runtime_context("SSE progress events executor evidence")

    worker_result = _run_workflow_with_event_persistence(
        db,
        task,
        required_claim_id=None,
        runtime=runtime,
    )
    persisted = (
        db.query(CodeAgentTaskEvent)
        .filter(CodeAgentTaskEvent.task_id == task.id)
        .order_by(CodeAgentTaskEvent.sequence)
        .all()
    )

    assert [stable_event_payload(event.payload) for event in persisted] == [
        stable_event_payload(event) for event in sync_events
    ]
    assert worker_result["stop_reason"] == sync_events[-1]["stop_reason"]
    assert worker_result["final_report"] == sync_events[-1]["result"]["final_report"]
