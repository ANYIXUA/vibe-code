"""Verify the pinned request timeout respects the remaining per-case budget."""
import io
from types import SimpleNamespace
from inspect_history import BASELINE, HERE, read
from contract import CASE_TIMEOUT, REQUEST_TIMEOUT

from app.evals.agent_e2e_runner import _isolated_settings
from app.services.model_gateway import ModelGateway
from app.services.model_governance import model_call_context


def test_transport_timeout_is_bounded_by_request_and_remaining_case_deadline(monkeypatch):
    settings = _isolated_settings().model_copy(update={
        "model_provider": "dashscope", "model_api_key": "offline",
        "model_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model_chat_model": read(BASELINE / "model-config.json")["model"],
        "model_timeout_seconds": REQUEST_TIMEOUT,
        "codeagent_agent_model_timeout_seconds": REQUEST_TIMEOUT,
        "codeagent_agent_deadline_seconds": CASE_TIMEOUT,
    })
    actual = []

    def response(self, request, *, timeout):
        actual.append(timeout)
        return io.BytesIO(b'{"choices":[{"message":{"content":"Offline test."}}]}')

    monkeypatch.setattr(ModelGateway, "_open_request", response)
    client = ModelGateway(settings)
    # This test isolates transport deadline propagation from durable accounting.
    client.accounting = SimpleNamespace(reserve=lambda **_: "offline", settle=lambda *_, **__: None)
    kwargs = {"messages": [{"role": "user", "content": "offline"}], "tools": []}
    client.chat_with_tools(**kwargs)
    with model_call_context(deadline_seconds=2):
        client.chat_with_tools(**kwargs)
    assert 24 < actual[0] <= REQUEST_TIMEOUT
    assert 0 < actual[1] <= 2
    registered = read(HERE / "online-preflight-v1/model-config.json")
    assert registered["timeout_seconds_per_logical_call"] == REQUEST_TIMEOUT
    assert registered["runtime_deadline_seconds"] == CASE_TIMEOUT

