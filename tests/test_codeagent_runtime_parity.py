from __future__ import annotations

from app.db.models import CodeAgentTaskEvent
from app.services.codeagent_event_sink import stable_event_payload
from app.services.codeagent_workflow import stream_codeagent_workflow_events
from app.workers.codeagent_worker import _run_workflow_with_event_persistence

from test_codeagent_agent_runtime import _runtime_context


def test_sync_and_worker_use_identical_runtime_events() -> None:
    db, task, request, runtime = _runtime_context("SSE progress events executor evidence")
    sync_events = list(
        stream_codeagent_workflow_events(
            request.query,
            request.requested_by,
            agent_name=request.agent_name,
            user_role=request.user_role,
            tool_gateway=runtime.gateway,
            task_id=request.task_id,
            session_id=request.session_id,
            tenant_id=request.tenant_id,
            permission_tags=list(request.permission_tags),
        )
    )

    worker_result = _run_workflow_with_event_persistence(db, task, runtime=runtime)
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
