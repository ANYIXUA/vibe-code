from io import BytesIO
import json
import time
import urllib.error

import pytest

from app.core.config import Settings
from app.services.model_errors import ModelGatewayError


def _settings(**overrides):
    fields = dict(
        model_api_key="test-token", model_base_url="http://127.0.0.1:8765/v1",
        model_chat_model="scripted", model_max_output_tokens=20,
        model_max_retries=0, model_task_token_budget=350,
    )
    return Settings(_env_file=None, **(fields | overrides))


def _chat(model):
    return model.chat(messages=[{"role": "user", "content": "hi"}])


def test_configuration_fails_before_transport(monkeypatch):
    from app.services.codeagent_local_model import LocalConfigurationError, build_local_model

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("unexpected model transport"))
    for settings in (
        _settings(model_api_key="", qwen_api_key=""),
        _settings(model_base_url="file:///tmp"),
        _settings(model_task_cost_budget=1.0),
    ):
        with pytest.raises(LocalConfigurationError):
            build_local_model(settings)


def test_known_usage_releases_reservation_and_failure_keeps_it(monkeypatch):
    from app.services.codeagent_local_model import build_local_model
    from app.services.model_governance import ModelAccounting

    model = build_local_model(_settings())
    responses = iter([
        {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 4, "completion_tokens": 2}},
        None, None,
    ])
    sent = []

    def transmit(*args, **kwargs):
        sent.append(args[0])
        response = next(responses)
        if response is None:
            raise urllib.error.URLError("test transport error")
        return BytesIO(json.dumps(response).encode())

    monkeypatch.setattr("urllib.request.urlopen", transmit)
    monkeypatch.setattr(ModelAccounting, "reserve", lambda *a, **k: pytest.fail("durable accounting invoked"))
    assert _chat(model).content == "ok"
    assert model.accounting.charged_tokens == 6
    for _ in range(2):
        with pytest.raises(ModelGatewayError) as failed:
            _chat(model)
        assert failed.value.code == "model_transport_error"
    with pytest.raises(ModelGatewayError) as blocked:
        _chat(model)
    assert blocked.value.code == "model_task_token_budget_exceeded"
    assert len(sent) == 3


def test_elapsed_deadline_and_cost_budget_do_not_send(monkeypatch):
    from app.services.codeagent_local_model import build_local_model

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("unexpected model transport"))
    model = build_local_model(_settings(), deadline=time.monotonic() - 1)
    with pytest.raises(ModelGatewayError) as blocked:
        _chat(model)
    assert blocked.value.code == "model_deadline_exceeded"
    settings = _settings(
        model_provider="test", model_task_cost_budget=0.00001,
        model_price_catalog={"test/scripted": {
            "input_per_million": 1, "output_per_million": 1, "currency": "USD", "version": "test",
        }},
    )
    with pytest.raises(ModelGatewayError) as blocked:
        _chat(build_local_model(settings))
    assert blocked.value.code == "model_task_cost_budget_exceeded"


def test_retry_reserves_separately_before_sending(monkeypatch):
    from app.services.codeagent_local_model import build_local_model

    model = build_local_model(_settings(model_max_retries=1, model_task_token_budget=180))
    sent = []

    def transmit(request, **kwargs):
        sent.append(request)
        raise urllib.error.URLError("test transport error")

    monkeypatch.setattr("urllib.request.urlopen", transmit)
    monkeypatch.setattr("app.services.model_gateway.time.sleep", lambda _: None)
    with pytest.raises(ModelGatewayError) as blocked:
        _chat(model)
    assert blocked.value.code == "model_task_token_budget_exceeded"
    assert len(sent) == 1
    call, = model.accounting.calls.values()
    assert call.status == "failed"
    assert call.error_code == "model_transport_error"


def test_response_past_deadline_settles_usage_without_delivering(monkeypatch):
    from app.services.codeagent_local_model import build_local_model

    now = [100.0]
    monkeypatch.setattr("app.services.model_gateway.time.monotonic", lambda: now[0])
    model = build_local_model(_settings(), deadline=101.0)

    def transmit(request, *, timeout):
        assert 0 < timeout <= 1
        now[0] = 101.1
        return BytesIO(b'{"choices":[{"message":{"content":"late"}}],"usage":{"prompt_tokens":4,"completion_tokens":2}}')

    monkeypatch.setattr("urllib.request.urlopen", transmit)
    with pytest.raises(ModelGatewayError) as blocked:
        _chat(model)
    assert blocked.value.code == "model_deadline_exceeded"
    assert model.accounting.charged_tokens == 6
