from pathlib import Path
import asyncio
import json
import sys
import time
from urllib.error import URLError
from urllib.request import Request

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))


@pytest.mark.parametrize("case_limited", [False, True])
def test_transport_deadline_cancels_response_before_settlement(tmp_path, monkeypatch, case_limited):
    from transport import Gateway, REQUEST_TIMEOUT, prior

    events = []
    gateway = Gateway(prior.isolated_settings("synthetic-offline-test"), tmp_path, None, 30)
    gateway.case_id = "dev-s01-001"
    gateway.case_deadline = time.monotonic() + (1 if case_limited else 20)
    gateway.logical_call = 1
    start_file = tmp_path / "http-starts/exchange-00001.json"
    body = b'{"model": "deepseek-v4.1-flash-1017"}'

    async def never_finishes(data, record):
        assert data == body
        assert json.loads(start_file.read_text(encoding="utf-8"))["request"]["model"] == prior.MODEL
        events.append("started")
        try:
            await asyncio.sleep(20)
        finally:
            events.append("cancelled")

    monkeypatch.setattr(gateway, "_exchange", never_finishes)
    with pytest.raises(URLError):
        gateway._open_request(Request(prior.ENDPOINT, data=body, method="POST"), timeout=2 if case_limited else 1)

    terminal = json.loads((tmp_path / "http/exchange-00001.json").read_text(encoding="utf-8"))
    assert events == ["started", "cancelled"]
    assert terminal["failure"] == ("case_timeout" if case_limited else "request_timeout")
    assert terminal["response_complete"] is False
    assert terminal["known_usage"] is None
    assert terminal["guard_charge_cny"] > 0
    assert REQUEST_TIMEOUT == 40


def test_shared_budget_refuses_request_before_writing_start(tmp_path, monkeypatch):
    from transport import Gateway, prior
    from app.services.model_errors import ModelGatewayError

    gateway = Gateway(prior.isolated_settings("synthetic-offline-test"), tmp_path, None, 30)
    gateway.charged_estimate = 29.999
    request = Request(prior.ENDPOINT, data=b'{"model": "deepseek-v4.1-flash-1017"}', method="POST")

    async def forbidden(*args):
        pytest.fail("budget-rejected request reached the transport")

    monkeypatch.setattr(gateway, "_exchange", forbidden)
    with pytest.raises(ModelGatewayError) as raised:
        gateway._open_request(request, timeout=40)
    assert raised.value.code == "eval_cost_cap"
    assert not list(tmp_path.iterdir())
