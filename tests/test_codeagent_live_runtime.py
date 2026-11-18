from dataclasses import replace
import json

from app.core.runtime import bind_runtime, get_runtime
from app.db.models import CodeAgentTaskEvent
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_event_sink import DatabaseEventSink
from app.services.codeagent_response_preview import read_response_preview
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.model_gateway import ModelAgentResponse, ModelGateway
from test_codeagent_durable_execution import durable_task
from test_codeagent_response_preview import MemoryRedis


def test_runtime_streams_before_return_and_commits_only_accepted_answer(durable_task):
    db, task, request = durable_task
    redis, visible = MemoryRedis(), []

    class StreamingModel:
        def chat_with_tools(self, **kwargs):
            raise AssertionError("Nonstreaming model method used")

        def stream_chat_with_tools(self, *, on_progress, **kwargs):
            on_progress({"event": "model_request_started", "request_id": "live-1", "model": "test", "attempt": 1})
            on_progress({"event": "model_content_delta", "request_id": "live-1", "model": "test", "delta": "Hello",
                         "first_token_ms": 3, "elapsed_ms": 3})
            visible.append(read_response_preview(redis, task_id=task.id, execution_claim_id=request.execution_claim_id,
                tenant_id=task.tenant_id, owner_username=task.requested_by))
            on_progress({"event": "model_response_received", "request_id": "live-1", "model": "test", "action": "finish",
                         "first_token_ms": 3, "elapsed_ms": 8})
            return ModelAgentResponse(ModelGateway._parse_agent_decision({"content": "Hello"}), "test", {})

    with bind_runtime(replace(get_runtime(), redis_client=redis)):
        sink = DatabaseEventSink(db)
        events = []
        for event in AgentRuntime(gateway=ToolPolicyGateway(db=db), model=StreamingModel()).run(request):
            sink.persist(task, event)
            events.append(event)

    assert visible[0]["text"] == "Hello"
    assert visible[0]["first_token_ms"] == 3
    db.refresh(task)
    assert task.status == "completed"
    assert task.final_report == "Hello"
    lifecycle = db.query(CodeAgentTaskEvent).filter(CodeAgentTaskEvent.event.in_(
        ["model_request_started", "model_response_received", "model_response_discarded"])).all()
    assert [event.event for event in lifecycle] == ["model_request_started", "model_response_received"]
    assert "Hello" not in json.dumps([event.payload for event in lifecycle])
    sequences = [event.sequence for event in db.query(CodeAgentTaskEvent).order_by(CodeAgentTaskEvent.sequence)]
    assert sequences == list(range(1, len(sequences) + 1))


def test_verifier_repair_discards_first_draft_before_next_request(durable_task):
    db, task, request = durable_task
    redis, states = MemoryRedis(), []

    class StreamingModel:
        calls = 0

        def chat_with_tools(self, **kwargs):
            raise AssertionError("Nonstreaming model method used")

        def stream_chat_with_tools(self, *, on_progress, **kwargs):
            self.calls += 1
            if self.calls == 2:
                states.append(read_response_preview(redis, task_id=task.id, execution_claim_id=request.execution_claim_id,
                    tenant_id=task.tenant_id, owner_username=task.requested_by))
            answer = "All tests passed." if self.calls == 1 else "Checks have not been run."
            sid = f"repair-{self.calls}"
            on_progress({"event": "model_request_started", "request_id": sid, "model": "test", "attempt": 1})
            on_progress({"event": "model_content_delta", "request_id": sid, "model": "test", "delta": answer,
                         "first_token_ms": 2, "elapsed_ms": 2})
            on_progress({"event": "model_response_received", "request_id": sid, "model": "test", "action": "finish",
                         "first_token_ms": 2, "elapsed_ms": 4})
            return ModelAgentResponse(ModelGateway._parse_agent_decision({"content": answer}), "test", {})

    model = StreamingModel()
    with bind_runtime(replace(get_runtime(), redis_client=redis)):
        result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model, max_turns=3).execute(request)
    assert result.stop_reason == "completed"
    assert model.calls == 2
    assert states[0]["state"] == "correcting"
    assert states[0]["text"] == ""
    assert "All tests passed" not in task.final_report
    rejected = db.query(CodeAgentTaskEvent).filter_by(event="model_response_discarded").one()
    assert rejected.payload["stream_id"] == "repair-1"
