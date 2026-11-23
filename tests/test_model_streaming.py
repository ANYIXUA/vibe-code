import io
import json
import urllib.error
import uuid

import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.db.base import Base
from app.db.model_call import ModelCall
from app.services.model_errors import ModelGatewayError
from app.services.model_gateway import ModelGateway
from app.services.model_governance import model_call_context


class Response(io.BytesIO):
    def __init__(self, body, content_type="text/event-stream", chunk_size=7):
        super().__init__(body)
        self.headers = {"Content-Type": content_type}
        self.chunk_size = chunk_size

    def read1(self, size=-1):
        return self.read(min(size, self.chunk_size))


def sse(*deltas, usage=None, done=True, finish_reason="stop"):
    chunks = [{"model": "scripted", "choices": [{"index": 0, "delta": delta}]} for delta in deltas]
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]})
    if usage:
        chunks.append({"choices": [], "usage": usage})
    body = b": heartbeat\r\n\r\n" + b"".join(
        ("data: " + json.dumps(chunk, ensure_ascii=False) + "\r\n\r\n").encode() for chunk in chunks
    )
    return body + (b"data: [DONE]\r\n\r\n" if done else b"")


@pytest.fixture
def gateway(bound_test_runtime):
    Base.metadata.create_all(bound_test_runtime.engine)
    return ModelGateway(Settings(_env_file=None, model_api_key="test-key", model_base_url="http://model.internal/v1",
                                 model_chat_model="scripted", model_max_retries=0, model_max_output_tokens=8192),
                        session_factory=bound_test_runtime.session_factory)


def calls(gateway):
    with gateway.accounting._transaction() as db:
        rows = list(db.scalars(select(ModelCall).order_by(ModelCall.created_at)))
        db.expunge_all()
        return rows


def run(gateway, monkeypatch, response, callback=None):
    sent = []
    events = []

    def transport(request, *, timeout):
        sent.append(json.loads(request.data))
        assert events[0]["event"] == "model_request_started"
        return response

    monkeypatch.setattr(gateway, "_open_request", transport)
    def progress(event):
        events.append(event)
        return callback(event) if callback else None
    result = gateway.stream_chat_with_tools(messages=[{"role": "user", "content": "hi"}], tools=[], on_progress=progress)
    return result, events, sent


def test_streams_fragmented_utf8_before_response_completion_and_accounts_usage(gateway, monkeypatch):
    response = Response(sse({"reasoning_content": "secret"}, {"content": "你"}, {"content": "好"},
                            usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}), chunk_size=1)
    observed = []
    def observe(event):
        if event["event"] == "model_content_delta":
            observed.append((event, response.tell(), len(response.getvalue())))
    result, events, sent = run(gateway, monkeypatch, response, observe)
    assert result.decision.final_answer == "你好"
    deltas = [event for event in events if event["event"] == "model_content_delta"]
    assert [event["delta"] for event in deltas] == ["你", "好"]
    assert all(0 <= event["first_token_ms"] <= event["elapsed_ms"] for event in deltas)
    assert any(event["event"] == "model_content_delta" and offset < size for event, offset, size in observed)
    assert events[-1]["action"] == "finish"
    assert events[0]["timeout_ms"] > 0
    assert events[0]["max_output_tokens"] == sent[0]["max_tokens"]
    progress = [event for event in events if event["event"] == "model_response_streaming"]
    assert len(progress) == 1 and events.index(progress[0]) < events.index(deltas[0])
    assert all(uuid.UUID(event["request_id"]) and event["attempt"] == 1 for event in events)
    assert "secret" not in json.dumps(events)
    assert sent[0]["stream"] is True and sent[0]["stream_options"] == {"include_usage": True}
    assert response.closed
    [call] = calls(gateway)
    assert call.status == "succeeded" and call.total_tokens == 6 and call.usage_known


def test_real_http_sse_emits_first_content_while_provider_is_still_waiting(gateway, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    first_visible = threading.Event()
    released = []
    events = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert request["stream"] is True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            first = {"choices": [{"delta": {"content": "首字"}}]}
            self.wfile.write(("data: " + json.dumps(first) + "\n\n").encode())
            self.wfile.flush()
            released.append(first_visible.wait(5))
            self.wfile.write(b'data: {"choices":[{"delta":{"content":" response"}}]}\n\ndata: [DONE]\n\n')
            self.wfile.flush()

        def log_message(self, *args):
            pass

    def progress(event):
        events.append(event)
        if event["event"] == "model_content_delta":
            first_visible.set()

    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setattr(gateway, "settings", gateway.settings.model_copy(
            update={"model_base_url": f"http://127.0.0.1:{server.server_port}/v1"}))
        try:
            result = gateway.stream_chat_with_tools(messages=[{"role": "user", "content": "hi"}],
                tools=[], on_progress=progress)
            assert released == [True]
            assert result.decision.final_answer == "首字 response"
            assert events[-1]["first_token_ms"] is not None
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_only_root_final_answer_string_streams_from_structured_protocol(gateway, monkeypatch):
    content = '{"action":"finish","reason_codes":[],"evidence_refs":[],"decision_summary":"private",' \
              '"final_answer":"你好\\nQuote: \\"ok\\" \\uD83D\\uDE00","tool_claims":[]}'
    result, events, _ = run(gateway, monkeypatch, Response(sse(*({"content": char} for char in content))))
    visible = "".join(e["delta"] for e in events if e["event"] == "model_content_delta")
    assert visible == '你好\nQuote: "ok" 😀'
    assert result.decision.final_answer == visible
    assert "private" not in json.dumps(events)


@pytest.mark.parametrize("content", ["```python\nprint('hello')\n```", "[说明](https://example.invalid) 正文", "`ready()` 返回状态"])
def test_markdown_first_answers_remain_visible(gateway, monkeypatch, content):
    result, events, _ = run(gateway, monkeypatch, Response(sse(*({"content": char} for char in content))))
    assert result.decision.final_answer == content
    assert "".join(e["delta"] for e in events if e["event"] == "model_content_delta") == content


def test_fenced_protocol_stays_out_of_preview(gateway, monkeypatch):
    content = '```json\n{"action":"finish","reason_codes":[],"evidence_refs":[],"decision_summary":"private","final_answer":"正文"}\n```'
    result, events, _ = run(gateway, monkeypatch, Response(sse(*({"content": char} for char in content))))
    assert not any(e["event"] == "model_content_delta" for e in events)


def test_native_tool_argument_fragments_and_nested_final_answer_stay_private(gateway, monkeypatch):
    response = Response(sse(
        {"reasoning_content": "hidden", "tool_calls": [{"index": 0, "id": "call_1", "type": "function",
            "function": {"name": "read_file", "arguments": '{"final_answer":'}}]},
        {"tool_calls": [{"index": 0, "function": {"arguments": '"private"}'}}]},
    ))
    result, events, _ = run(gateway, monkeypatch, response)
    assert result.decision.tool_call.arguments == {"final_answer": "private"}
    assert result.decision.tool_call.name == "read_file"
    assert not any(e["event"] == "model_content_delta" for e in events)
    assert events[-1]["first_token_ms"] is None


@pytest.mark.parametrize("has_headers", [False, True])
def test_json_response_to_stream_request_uses_one_honest_complete_delta(gateway, monkeypatch, has_headers):
    response = Response(json.dumps({"choices": [{"message": {"content": "complete"}}]}).encode(), "application/json")
    if not has_headers:
        del response.headers
    result, events, sent = run(gateway, monkeypatch, response)
    assert result.decision.final_answer == "complete" and len(sent) == 1
    assert [e["delta"] for e in events if e["event"] == "model_content_delta"] == ["complete"]


@pytest.mark.parametrize("body", [b'[]', b'null', b'"private"', b'{"choices":[null]}'])
def test_invalid_json_response_cannot_strand_accounting_reservation(gateway, monkeypatch, body):
    response = Response(body, "application/json")
    with pytest.raises(ModelGatewayError) as error:
        run(gateway, monkeypatch, response)
    assert error.value.code == "invalid_model_output" and response.closed
    [call] = calls(gateway)
    assert call.status == "failed"


@pytest.mark.parametrize("raises", [False, True])
def test_interrupt_closes_and_settles_without_retry(gateway, monkeypatch, raises):
    gateway.settings.model_max_retries = 2
    response = Response(sse({"content": "draft"}, {"content": "never"}))
    def interrupt(event):
        if event["event"] == "model_content_delta":
            if raises:
                raise RuntimeError("private callback detail")
            return False
    with pytest.raises(ModelGatewayError) as error:
        run(gateway, monkeypatch, response, interrupt)
    assert error.value.code == "model_interrupted" and not error.value.retryable
    assert response.closed
    [call] = calls(gateway)
    assert call.status == "failed" and call.error_code == "model_interrupted"
    assert not call.usage_known and call.charged_tokens == call.reserved_tokens


@pytest.mark.parametrize("body", [b'data: {bad}\n\n', sse({"content": "partial"}, done=False)],
                         ids=["invalid-json", "missing-done"])
def test_malformed_and_incomplete_streams_settle_as_failed(gateway, monkeypatch, body):
    response = Response(body, chunk_size=65536)
    with pytest.raises(ModelGatewayError):
        run(gateway, monkeypatch, response)
    assert response.closed
    [call] = calls(gateway)
    assert call.status == "failed" and call.error_code == "invalid_model_output"


def test_long_stream_with_frame_overhead_delivers_the_complete_answer(gateway, monkeypatch):
    chunk = {
        "id": "chatcmpl-0123456789abcdef",
        "object": "chat.completion.chunk",
        "created": 1795140000,
        "model": "deepseek-v4-heretic:latest",
        "system_fingerprint": "fp_ollama",
        "choices": [{"index": 0, "delta": {"reasoning_content": "private"}, "finish_reason": None}],
    }
    frame = ("data: " + json.dumps(chunk, separators=(",", ":")) + "\n\n").encode()
    body = frame * 5200 + sse({"content": "完整答复"}, usage={
        "prompt_tokens": 100, "completion_tokens": 5201, "total_tokens": 5301,
    })
    assert len(body) > 1024 * 1024
    result, events, sent = run(gateway, monkeypatch, Response(body, chunk_size=16384))
    assert sent[0]["max_tokens"] == 8192
    assert result.decision.final_answer == "完整答复"
    assert "private" not in json.dumps(events)
    [call] = calls(gateway)
    assert call.status == "succeeded" and call.completion_tokens == 5201


@pytest.mark.parametrize(("content_type", "length"), [
    ("text/event-stream", 4 * 1024 * 1024 + 1),
    ("application/json", 1024 * 1024 + 1),
])
def test_response_byte_limit_has_a_distinct_error(gateway, monkeypatch, content_type, length):
    response = Response(b"x" * length, content_type=content_type, chunk_size=16384)
    with pytest.raises(ModelGatewayError) as error:
        run(gateway, monkeypatch, response)
    assert error.value.code == "model_response_too_large"
    assert not error.value.retryable and response.closed
    [call] = calls(gateway)
    assert call.status == "failed" and call.error_code == "model_response_too_large"


def test_output_limit_rejects_even_parseable_plain_text(gateway, monkeypatch):
    content = "function bubbleSort(arr) { for (let i = 0; i <"
    response = Response(sse({"content": content}, finish_reason="length",
                            usage={"prompt_tokens": 4, "completion_tokens": 1024, "total_tokens": 1028}))
    with pytest.raises(ModelGatewayError) as error:
        run(gateway, monkeypatch, response)
    assert error.value.code == "model_output_truncated"
    [call] = calls(gateway)
    assert call.status == "failed" and call.finish_reason == "length" and call.completion_tokens == 1024


def test_nonstreaming_agent_output_limit_rejects_plain_text(gateway, monkeypatch):
    monkeypatch.setattr(gateway, "_post_json", lambda *args, **kwargs: {"choices": [{
        "message": {"content": "Half of an answer"}, "finish_reason": "length",
    }]})
    with pytest.raises(ModelGatewayError) as error:
        gateway.chat_with_tools(messages=[], tools=[])
    assert error.value.code == "model_output_truncated"


def test_provider_retry_has_new_request_id_and_separate_accounting(gateway, monkeypatch):
    gateway.settings.model_max_retries = 1
    responses = [urllib.error.HTTPError("http://private", 503, "private", {}, None), Response(sse({"content": "ok"}))]
    events = []
    def transport(request, *, timeout):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response
    monkeypatch.setattr(gateway, "_open_request", transport)
    monkeypatch.setattr("app.services.model_gateway.time.sleep", lambda delay: None)
    result = gateway.stream_chat_with_tools(messages=[], tools=[], on_progress=events.append)
    assert result.decision.final_answer == "ok"
    starts = [e for e in events if e["event"] == "model_request_started"]
    assert [e["attempt"] for e in starts] == [1, 2] and starts[0]["request_id"] != starts[1]["request_id"]
    assert [call.status for call in calls(gateway)] == ["failed", "succeeded"]
    assert "private" not in json.dumps(events)


def test_expired_admission_releases_reservation_without_transport(gateway, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.services.model_gateway.time.monotonic", lambda: clock[0])
    reserve = gateway.accounting.reserve
    def slow_reserve(**kwargs):
        call_id = reserve(**kwargs)
        clock[0] = 110.0
        return call_id
    monkeypatch.setattr(gateway.accounting, "reserve", slow_reserve)
    with model_call_context(deadline_seconds=1):
        with pytest.raises(ModelGatewayError) as error:
            gateway.stream_chat_with_tools(messages=[], tools=[], on_progress=lambda e: None)
    assert error.value.code == "model_deadline_exceeded"
    [call] = calls(gateway)
    assert call.status == "failed" and call.usage_known and call.charged_tokens == 0


def test_cancellation_before_io_releases_budget_and_never_opens_transport(gateway, monkeypatch):
    monkeypatch.setattr(gateway, "_open_request", lambda *a, **kw: pytest.fail("request sent after interruption"))
    with pytest.raises(ModelGatewayError) as error:
        gateway.stream_chat_with_tools(messages=[], tools=[], on_progress=lambda e: False)
    assert error.value.code == "model_interrupted"
    [call] = calls(gateway)
    assert call.status == "failed" and call.usage_known and call.charged_tokens == 0


def test_first_visible_latency_ignores_reasoning_and_empty_provider_deltas(gateway, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.services.model_gateway.time.monotonic", lambda: clock[0])
    class DelayedResponse(Response):
        def read1(self, size=-1):
            clock[0] += 0.25
            return super().read1(size)
    response = DelayedResponse(sse({"reasoning_content": "private"}, {"content": ""}, {"content": "answer"}), chunk_size=100)
    _, events, _ = run(gateway, monkeypatch, response)
    delta = next(e for e in events if e["event"] == "model_content_delta")
    assert delta["first_token_ms"] >= 750
    assert events[-1]["first_token_ms"] == delta["first_token_ms"]


def test_deadline_during_stream_closes_and_settles_without_retry(gateway, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.services.model_gateway.time.monotonic", lambda: clock[0])
    class ExpiredResponse(Response):
        def read1(self, size=-1):
            clock[0] = 102.0
            return super().read1(size)
    response = ExpiredResponse(sse({"content": "late"}))
    with model_call_context(deadline_seconds=1):
        with pytest.raises(ModelGatewayError) as error:
            run(gateway, monkeypatch, response)
    assert error.value.code == "model_deadline_exceeded" and response.closed
    [call] = calls(gateway)
    assert call.status == "failed" and not call.usage_known


def test_truncated_transport_after_visible_text_is_not_retried(gateway, monkeypatch):
    gateway.settings.model_max_retries = 2
    body = sse({"content": "draft"})
    class BrokenResponse(Response):
        def read1(self, size=-1):
            if self.tell() >= len(body):
                raise OSError("private upstream info")
            return self.read(len(body) - 16)
    response = BrokenResponse(body[:-16])
    # Drop the DONE marker and fail the transport after the complete content frame.
    def fail_on_eof(size=-1):
        chunk = response.read(size)
        if not chunk:
            raise OSError("private upstream info")
        return chunk
    response.read1 = fail_on_eof
    with pytest.raises(ModelGatewayError) as error:
        run(gateway, monkeypatch, response)
    assert error.value.code == "model_transport_error" and response.closed
    assert len(calls(gateway)) == 1


def test_nested_protocol_strings_never_become_preview(gateway, monkeypatch):
    content = '{"action":"call_tool","reason_codes":[],"evidence_refs":[],"decision_summary":"private",' \
              '"tool_call":{"id":"call_1","name":"read_file","arguments":{"final_answer":"hidden"}},"final_answer":null}'
    result, events, _ = run(gateway, monkeypatch, Response(sse(*({"content": char} for char in content))))
    assert result.decision.action == "call_tool"
    assert not any(event["event"] == "model_content_delta" for event in events)


def test_usage_received_before_malformed_tail_is_still_settled(gateway, monkeypatch):
    body = sse({"content": "draft"}, usage={"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}, done=False)
    response = Response(body + b"data: broken\n\n")
    with pytest.raises(ModelGatewayError):
        run(gateway, monkeypatch, response)
    [call] = calls(gateway)
    assert call.status == "failed" and call.usage_known and call.total_tokens == 7


def test_timeout_at_total_deadline_uses_deadline_error(gateway, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.services.model_gateway.time.monotonic", lambda: clock[0])
    def timeout(request, *, timeout):
        clock[0] = 102.0
        raise TimeoutError("private")
    monkeypatch.setattr(gateway, "_open_request", timeout)
    with model_call_context(deadline_seconds=1):
        with pytest.raises(ModelGatewayError) as error:
            gateway.stream_chat_with_tools(messages=[], tools=[], on_progress=lambda e: None)
    assert error.value.code == "model_deadline_exceeded"


def test_attachment_stream_uses_pinned_transport_and_audit_metadata(gateway, monkeypatch, tmp_path, bound_test_runtime):
    from datetime import datetime, timedelta, timezone
    from app.api.routes import code_agent
    from app.db.models import CodeAgentAttachmentTask, CodeAgentTask
    from app.services.codeagent_attachments import configured_attachment_model, store_attachment
    from app.services.persistence import update_codeagent_task_running

    gateway.settings.codeagent_attachment_root = str(tmp_path)
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *a, **kw: "1-0")
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    with bound_test_runtime.session_factory() as db:
        file = store_attachment(db, gateway.settings, io.BytesIO(b"evidence"), "notes.txt", "default", "alice")
        queued = code_agent.queue_codeagent_task(code_agent.CodeAgentTaskRequest(file_id=file.id, query="explain"), user, db)
        task_id = queued["task"]["task_id"]
        task = db.get(CodeAgentTask, task_id)
        update_codeagent_task_running(db, task, claim_id="claim")
        binding = db.get(CodeAgentAttachmentTask, task_id)
        binding.model_route = configured_attachment_model(gateway.settings)
        binding.deadline_at = datetime.now(timezone.utc) + timedelta(minutes=2)
        binding.state = {"refs": ["F0P1"]}
        db.commit()
    monkeypatch.setattr(gateway, "_open_request", lambda *a, **kw: pytest.fail("unpinned transport"))
    monkeypatch.setattr(gateway, "_open_attachment_request", lambda *a, **kw: Response(sse({"content": "answer"})))
    with model_call_context(task_id=task_id, tenant_id="default", execution_claim_id="claim",
                            attachment_refs=["F0P1"], attachment_bytes=12):
        result = gateway.stream_chat_with_tools(messages=[], tools=[], on_progress=lambda e: None)
    assert result.decision.final_answer == "answer"
    [call] = calls(gateway)
    assert call.attachment_request["endpoint"] == "http://model.internal/v1/chat/completions"
