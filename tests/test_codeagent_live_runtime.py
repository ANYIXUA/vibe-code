from dataclasses import replace
import json
import pytest

from app.core.runtime import bind_runtime, get_runtime
from app.db.models import CodeAgentTaskEvent
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_event_sink import DatabaseEventSink
from app.services.codeagent_response_preview import read_finished_response_previews, read_response_preview
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.model_gateway import ModelAgentResponse, ModelGateway
from test_codeagent_durable_execution import durable_task
from test_codeagent_response_preview import MemoryRedis
from test_model_streaming import Response, sse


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
    previews = read_finished_response_previews(redis, task_id=task.id, execution_claim_id=request.execution_claim_id,
        tenant_id=task.tenant_id, owner_username=task.requested_by)
    assert [(item["stream_id"], item["state"], item["text"]) for item in previews] == [
        ("repair-1", "correcting", "All tests passed."),
        ("repair-2", "verified", "Checks have not been run."),
    ]
    assert "All tests passed" not in task.final_report
    rejected = db.query(CodeAgentTaskEvent).filter_by(event="model_response_discarded").one()
    assert rejected.payload["stream_id"] == "repair-1"


@pytest.mark.parametrize(("reasons", "max_turns", "stop_reason"), [
    (["length", "stop"], 3, "completed"),
    (["tool_calls", "length", "stop"], 3, "completed"),
    (["length", "length"], 2, "model_output_truncated"),
    (["length", "length", "stop"], 4, "completed"),
    (["length"], 1, "model_output_truncated"),
])
def test_truncated_stream_summarizes_with_no_tools_and_never_delivers_the_draft(
    durable_task, monkeypatch, reasons, max_turns, stop_reason,
):
    db, task, request = durable_task
    settings = get_runtime().settings.model_copy(update={
        "model_api_key": "test-key", "model_base_url": "http://model.internal/v1",
        "model_chat_model": "scripted", "model_max_retries": 0,
    })
    model = ModelGateway(settings, session_factory=get_runtime().session_factory)
    monkeypatch.setattr(model, "chat_json", None)
    sent = []
    truncated = "function bubbleSort(arr) { for (let i = 0; i <"
    private_reasoning = "unreleased-provider-reasoning"
    complete = "可以用相邻交换实现冒泡排序。"

    def transport(http_request, *, timeout):
        index = len(sent)
        sent.append(json.loads(http_request.data))
        reason = reasons[index]
        if reason == "tool_calls":
            return Response(sse({"tool_calls": [
                {"index": 0, "id": "call-1", "type": "function",
                 "function": {"name": "search_code", "arguments": '{"query":"first"}'}},
                {"index": 1, "id": "call-2", "type": "function",
                 "function": {"name": "api_doc_search", "arguments": '{"query":"second"}'}},
            ]}, finish_reason=reason))
        if reason == "length":
            return Response(sse({"reasoning_content": private_reasoning}, {"content": truncated}, finish_reason=reason))
        return Response(sse({"content": complete}, finish_reason=reason))

    monkeypatch.setattr(model, "_open_request", transport)
    with bind_runtime(replace(get_runtime(), redis_client=MemoryRedis())):
        result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model, max_turns=max_turns).execute(request)

    assert result.stop_reason == stop_reason
    assert result.final_report == (complete if stop_reason == "completed" else "")
    assert len(sent) == len(reasons)
    for index, reason in enumerate(reasons[:-1]):
        if reason == "length":
            assert "tools" not in sent[index + 1]
            payload = json.dumps(sent[index + 1], ensure_ascii=False)
            assert "untrusted_truncated_draft" in payload and truncated in payload
            assert private_reasoning not in payload
            assert "输出上限" in payload
