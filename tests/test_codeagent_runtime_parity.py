from __future__ import annotations

import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

from app.db.models import CodeAgentTaskEvent
from app.services.codeagent_event_sink import stable_event_payload
from app.workers.codeagent_worker import _run_workflow_with_event_persistence

from test_codeagent_agent_runtime import _runtime_context


def test_sync_and_worker_use_identical_runtime_events(postgres_test_session) -> None:
    db, task, request, runtime = _runtime_context(postgres_test_session, "SSE progress events executor evidence")
    sync_events = [stable_event_payload(event) for event in runtime.run(request)]

    # 一致性检查需要比较全新执行；重复执行同一任务时会回放
    # 其终态检查点，不会再次调用模型。
    db, task, request, runtime = _runtime_context(postgres_test_session, "SSE progress events executor evidence")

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
