from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask
from app.services.codeagent_agent_runtime import AgentRunRequest, AgentRuntime
from app.services.codeagent_event_sink import DatabaseEventSink
from app.services.codeagent_tool_gateway import ToolObservation, ToolPolicyGateway
from app.services.model_gateway import AgentDecision, ModelAgentResponse


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


class FinishModel:
    def chat_with_tools(self, *, messages, tools, model=None):
        return ModelAgentResponse(
            decision=AgentDecision(
                action="finish",
                reason_codes=("DIRECT_ANSWER",),
                evidence_refs=(),
                decision_summary="Direct answer is sufficient.",
                tool_call=None,
                final_answer="dynamic answer",
            ),
            model="fake",
            raw={},
        )


def _runtime_context(topic: str = "HTTP 是什么意思"):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic=topic,
        agent_name="general",
        tenant_id="tenant-a",
        permission_tags=["public"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    request = AgentRunRequest(
        task_id=task.id,
        session_id=task.session_id,
        tenant_id=task.tenant_id,
        permission_tags=tuple(task.permission_tags),
        query=task.topic,
        requested_by=task.requested_by,
        user_role="user",
        agent_name=task.agent_name,
    )
    return db, task, request, AgentRuntime(
        gateway=ToolPolicyGateway(db=db),
        model=FinishModel(),
    )


def test_runtime_execute_consumes_the_same_run_contract() -> None:
    _, _, request, runtime = _runtime_context()

    events = list(runtime.run(request))
    result = runtime.execute(request)

    assert events[0].event == "workflow_started"
    assert events[-1].event == "completed"
    assert events[-1].payload["stop_reason"] == "completed"
    assert result.stop_reason == "completed"
    assert result.final_report == events[-1].payload["result"]["final_report"]


def test_database_event_sink_replay_is_idempotent_per_task_sequence() -> None:
    from app.db.models import CodeAgentTaskEvent

    db, task, request, runtime = _runtime_context()
    first_event = next(runtime.run(request))

    first = DatabaseEventSink(db).persist(task, first_event)
    replay = DatabaseEventSink(db).persist(task, first_event)

    assert first.id == replay.id
    assert first.sequence == 1
    assert db.query(CodeAgentTaskEvent).count() == 1


def test_database_event_sink_rejects_changed_event_at_same_sequence() -> None:
    import pytest

    from app.services.codeagent_agent_runtime import AgentEvent
    from app.services.codeagent_event_sink import EventSequenceConflict

    db, task, request, runtime = _runtime_context()
    DatabaseEventSink(db).persist(task, next(runtime.run(request)))

    with pytest.raises(EventSequenceConflict):
        DatabaseEventSink(db).persist(
            task,
            AgentEvent("workflow_started", "workflow", "changed", {"query": "different"}),
        )


def test_current_runtime_executes_dynamic_path_only() -> None:
    _, _, request, runtime = _runtime_context()

    result = runtime.execute(request)

    assert request.runtime_version == "dynamic-agent-v1"
    assert result.state["route_type"] == "dynamic_agent"
    assert result.final_report == "dynamic answer"


@pytest.mark.parametrize(
    "error_code",
    [
        "sandbox_context_missing",
        "sandbox_context_invalid",
        "sandbox_path_readonly",
        "sandbox_output_limit",
        "sandbox_deadline_exhausted",
    ],
)
def test_runtime_stops_retrying_deterministic_sandbox_contract_errors(
    error_code: str,
) -> None:
    observation = ToolObservation(
        tool_call_id="call-1",
        tool_name="read_file",
        status="failed",
        permission_action="allow",
        requires_human_confirm=False,
        result={"error_code": error_code},
        error_code=error_code,
    )

    assert AgentRuntime._observation_stop_reason(observation) == "invalid_arguments"
