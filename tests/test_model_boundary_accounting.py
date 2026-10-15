from __future__ import annotations

import io
import json
import threading
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.services.model_gateway import ModelGateway, ModelGatewayError, evaluate_model_governance


@pytest.fixture
def model_db(tmp_path):
    from app.db.base import Base
    from app.db import models  # noqa: F401

    engine = create_engine(f"sqlite:///{tmp_path / 'model.db'}", connect_args={"timeout": 10})
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def settings(**extra):
    values = dict(_env_file=None, model_api_key="synthetic-key", model_provider="test",
                  model_base_url="https://provider.invalid/v1", model_chat_model="test-model",
                  model_max_retries=0, model_max_output_tokens=16)
    values.update(extra)
    return Settings(**values)


def response(payload=None):
    return io.BytesIO(json.dumps(payload or {"choices": [{"message": {"content": "answer"}}]}).encode())


@pytest.mark.parametrize("status,attempts,code,retryable", [
    (400, 1, "model_bad_request", False), (401, 1, "model_authentication", False),
    (403, 1, "model_permission_denied", False), (422, 1, "model_bad_request", False),
    (429, 3, "model_rate_limited", True), (503, 3, "model_unavailable", True),
])
def test_http_classification_bounds_outbound_attempts(model_db, monkeypatch, status, attempts, code, retryable):
    sent = []
    def send(request, **kwargs):
        sent.append(request)
        raise urllib.error.HTTPError(request.full_url, status, "synthetic-secret", {}, None)
    monkeypatch.setattr("urllib.request.urlopen", send)
    gateway = ModelGateway(settings(model_max_retries=2), session_factory=model_db)
    with pytest.raises(ModelGatewayError) as caught:
        gateway.chat(messages=[{"role": "user", "content": "hello"}])
    assert len(sent) == attempts
    assert (caught.value.code, caught.value.status, caught.value.retryable) == (code, status, retryable)
    assert caught.value.retry_budget_consumed is True
    assert "synthetic-secret" not in str(caught.value)
    from app.db.model_call import ModelCall
    with model_db() as db:
        calls = db.scalars(select(ModelCall)).all()
        assert len(calls) == attempts
        assert all(call.error_code == code and call.status == "failed" for call in calls)


def test_strict_redaction_applies_to_wire_and_output_limit(model_db, monkeypatch):
    sent = []
    def send(request, **kwargs):
        sent.append(json.loads(request.data))
        return response()
    monkeypatch.setattr("urllib.request.urlopen", send)
    ModelGateway(settings(model_prompt_redaction="strict"), session_factory=model_db).chat(
        messages=[{"role": "user", "content": 'password=synthetic-password token: abcdefghijk email a@example.test phone 13800138000 postgres://user:pass@db/app'}])
    body = json.dumps(sent[0])
    assert all(value not in body for value in ("synthetic-password", "abcdefghijk", "a@example.test", "13800138000", "user:pass"))
    assert sent[0]["max_tokens"] == 16


@pytest.mark.parametrize("control", [{"model_max_prompt_tokens": 1}, {"model_daily_token_budget": 1}, {"model_monthly_cost_budget": 1}])
def test_admission_denied_before_http(model_db, monkeypatch, control):
    def forbidden(*args, **kwargs):
        pytest.fail("Quota or missing pricing must deny before HTTP")
    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    with pytest.raises(ModelGatewayError):
        ModelGateway(settings(**control), session_factory=model_db).chat(messages=[{"role": "user", "content": "hello"}])


def test_usage_context_price_snapshot_and_restart_charge(model_db, monkeypatch):
    from app.db.model_call import ModelCall, ModelQuotaBucket
    from app.services.model_governance import model_call_context
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: response({
        "model": "test-model", "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}))
    active = settings(model_daily_token_budget=1000, model_monthly_cost_budget=1,
        model_price_catalog={"test/test-model": {"input_per_million": "2", "output_per_million": "4", "currency": "USD", "version": "test-v1"}})
    with model_call_context(task_id="task-1", turn=3, attempt=2, execution_claim_id="claim-1"):
        ModelGateway(active, session_factory=model_db).chat(messages=[{"role": "user", "content": "hi"}])
    with model_db() as db:
        call = db.scalar(select(ModelCall))
        assert (call.task_id, call.turn, call.attempt, call.execution_claim_id) == ("task-1", 3, 2, "claim-1")
        assert call.usage_known and call.total_tokens == 15
        assert call.charged_cost == Decimal("0.00004")
        assert call.price_snapshot["version"] == "test-v1"
        assert call.finish_reason == "stop"
        assert sum(bucket.charged_tokens for bucket in db.scalars(select(ModelQuotaBucket))
                   if bucket.key.startswith('global:')) == 15
        assert db.get(ModelQuotaBucket, 'task:task-1:tokens').charged_tokens == 15
    # A fresh gateway cannot forget already consumed quota.
    with pytest.raises(ModelGatewayError, match="budget"):
        ModelGateway(active.model_copy(update={"model_daily_token_budget": 15}), session_factory=model_db).chat(messages=[{"role": "user", "content": "hi"}])


@pytest.mark.parametrize("usage", [None, {"total_tokens": 1}, {"prompt_tokens": -1, "completion_tokens": 0}, {"prompt_tokens": True, "completion_tokens": 1}])
def test_unknown_usage_keeps_reservation(model_db, monkeypatch, usage):
    from app.db.model_call import ModelCall, ModelQuotaBucket
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: response({"choices": [{"message": {"content": "ok"}}], "usage": usage}))
    ModelGateway(settings(), session_factory=model_db).chat(messages=[{"role": "user", "content": "hello"}])
    with model_db() as db:
        call = db.scalar(select(ModelCall))
        assert not call.usage_known and call.total_tokens is None
        assert call.charged_tokens == call.reserved_tokens > 16
        assert sum(bucket.charged_tokens for bucket in db.scalars(select(ModelQuotaBucket))) == call.reserved_tokens


def test_concurrent_admission_reserves_before_unlocked_provider(model_db, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    def send(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return response()
    monkeypatch.setattr("urllib.request.urlopen", send)
    active = settings(model_daily_token_budget=250)
    def run():
        return ModelGateway(active, session_factory=model_db).chat(messages=[{"role": "user", "content": "hi"}])
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run)
        assert entered.wait(5)
        second = pool.submit(run)
        try:
            with pytest.raises(ModelGatewayError, match="budget"):
                second.result(timeout=3)
        finally:
            release.set()
        assert first.result(timeout=3).content == "answer"


def test_unsupported_switches_never_make_governance_green():
    report = evaluate_model_governance(settings(model_prompt_redaction="strict", model_max_prompt_tokens=6000,
        model_daily_token_budget=500000, model_monthly_cost_budget=1000,
        model_circuit_breaker_enabled=True, model_fallback_enabled=True, model_audit_enabled=True))
    assert report["status"] == "warning" and not report["ready_for_pilot"]
    assert report["capabilities"]["fallback"]["implemented"] is False
    assert report["capabilities"]["circuit_breaker"]["enabled"] is False


def test_redaction_preserves_tool_parameter_schema(model_db, monkeypatch):
    sent = []
    def send(request, **kwargs):
        sent.append(json.loads(request.data))
        return response()
    monkeypatch.setattr('urllib.request.urlopen', send)
    gateway = ModelGateway(settings(model_prompt_redaction='strict'), session_factory=model_db)
    gateway.chat_with_tools(messages=[{'role': 'user', 'content': 'password=synthetic-secret'}], tools=[{
        'name': 'check_password', 'description': 'Validate a password',
        'input_schema': {'type': 'object', 'properties': {'password': {'type': 'string'}}, 'required': ['password']},
    }])
    assert sent[0]['tools'][0]['function']['parameters']['properties']['password'] == {'type': 'string'}
    assert 'synthetic-secret' not in json.dumps(sent[0])


def test_deadline_exhaustion_denies_before_http(model_db, monkeypatch):
    from app.services.model_governance import model_call_context
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: pytest.fail('deadline elapsed'))
    with model_call_context(task_id='expired', deadline_seconds=0), pytest.raises(ModelGatewayError) as caught:
        ModelGateway(settings(), session_factory=model_db).chat(messages=[{'role': 'user', 'content': 'hi'}])
    assert caught.value.code == 'model_deadline_exceeded'


def test_task_token_budget_survives_gateway_restart_and_isolated_from_other_tasks(model_db, monkeypatch):
    from app.services.model_governance import model_call_context
    sent = []
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: sent.append(1) or response())
    active = settings(model_task_token_budget=250)
    with model_call_context(task_id='bounded-task'):
        ModelGateway(active, session_factory=model_db).chat(messages=[{'role': 'user', 'content': 'hi'}])
        with pytest.raises(ModelGatewayError) as caught:
            ModelGateway(active, session_factory=model_db).chat(messages=[{'role': 'user', 'content': 'hi'}])
    assert caught.value.code == 'model_task_token_budget_exceeded'
    with model_call_context(task_id='another-task'):
        ModelGateway(active, session_factory=model_db).chat(messages=[{'role': 'user', 'content': 'hi'}])
    assert len(sent) == 2


def test_task_cost_budget_requires_known_pricing_before_send(model_db, monkeypatch):
    from app.services.model_governance import model_call_context
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: pytest.fail('missing price'))
    with model_call_context(task_id='priced-task'), pytest.raises(ModelGatewayError) as caught:
        ModelGateway(settings(model_task_cost_budget=1), session_factory=model_db).chat(
            messages=[{'role': 'user', 'content': 'hi'}])
    assert caught.value.code == 'model_pricing_unavailable'


def test_task_quota_settlement_refunds_reservation_but_not_unknown_usage(model_db, monkeypatch):
    from app.db.model_call import ModelQuotaBucket
    from app.services.model_governance import model_call_context
    replies = [response({'choices': [{'message': {'content': 'answer'}}],
                         'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}), response()]
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: replies.pop(0))
    with model_call_context(task_id='settled-task'):
        gateway = ModelGateway(settings(model_task_token_budget=250), session_factory=model_db)
        gateway.chat(messages=[{'role': 'user', 'content': 'hi'}])
        gateway.chat(messages=[{'role': 'user', 'content': 'hi'}])
    with model_db() as db:
        bucket = db.get(ModelQuotaBucket, 'task:settled-task:tokens')
        assert bucket and 15 < bucket.charged_tokens < 250


def test_nested_model_context_inherits_task_and_tighter_limits():
    from app.services.model_governance import model_call_context, current_model_context
    with model_call_context(task_id='parent', task_token_budget=100, task_cost_budget=2):
        with model_call_context(deadline_seconds=1, task_token_budget=200, task_cost_budget=3):
            context = current_model_context()
            assert context.task_id == 'parent'
            assert context.task_token_budget == 100 and context.task_cost_budget == 2


def test_task_cost_limit_is_enforced_after_usage_settlement(model_db, monkeypatch):
    from app.services.model_governance import model_call_context
    sent = []
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: sent.append(1) or response())
    active = settings(model_task_cost_budget=0.00025, model_price_catalog={
        'test/test-model': {'input_per_million': '1', 'output_per_million': '1',
                            'currency': 'USD', 'version': 'synthetic-test-v1'}})
    with model_call_context(task_id='cost-limited'):
        ModelGateway(active, session_factory=model_db).chat(messages=[{'role': 'user', 'content': 'hi'}])
        with pytest.raises(ModelGatewayError) as caught:
            ModelGateway(active, session_factory=model_db).chat(messages=[{'role': 'user', 'content': 'hi'}])
    assert caught.value.code == 'model_task_cost_budget_exceeded' and len(sent) == 1


def test_unknown_historical_task_cost_cannot_be_ignored_when_enabling_cost_cap(model_db, monkeypatch):
    from app.services.model_governance import model_call_context
    sent = []
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: sent.append(1) or response())
    with model_call_context(task_id='historical-unknown-cost'):
        ModelGateway(settings(), session_factory=model_db).chat(messages=[{'role': 'user', 'content': 'hi'}])
        active = settings(model_task_cost_budget=1, model_price_catalog={
            'test/test-model': {'input_per_million': '1', 'output_per_million': '1',
                                'currency': 'USD', 'version': 'synthetic-test-v1'}})
        with pytest.raises(ModelGatewayError) as caught:
            ModelGateway(active, session_factory=model_db).chat(messages=[{'role': 'user', 'content': 'hi'}])
    assert caught.value.code == 'model_pricing_unavailable' and len(sent) == 1


def test_task_budget_concurrent_admission_cannot_overspend(model_db, monkeypatch):
    from app.services.model_governance import model_call_context
    entered, release = threading.Event(), threading.Event()
    def send(*a, **k):
        entered.set()
        assert release.wait(5)
        return response()
    monkeypatch.setattr('urllib.request.urlopen', send)
    active = settings(model_task_token_budget=250)
    def run():
        with model_call_context(task_id='concurrent-task'):
            return ModelGateway(active, session_factory=model_db).chat(messages=[{'role': 'user', 'content': 'hi'}])
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run)
        assert entered.wait(5)
        second = pool.submit(run)
        try:
            with pytest.raises(ModelGatewayError) as caught:
                second.result(timeout=3)
            assert caught.value.code == 'model_task_token_budget_exceeded'
        finally:
            release.set()
        assert first.result(timeout=3).content == 'answer'


def test_inherited_context_cannot_relax_gateway_task_limits(model_db, monkeypatch):
    from app.services.model_governance import model_call_context
    sent = []
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: sent.append(1) or response())
    with model_call_context(task_id='strict-gateway', task_token_budget=1000):
        gateway = ModelGateway(settings(model_task_token_budget=250), session_factory=model_db)
        gateway.chat(messages=[{'role': 'user', 'content': 'hi'}])
        with pytest.raises(ModelGatewayError) as caught:
            gateway.chat(messages=[{'role': 'user', 'content': 'hi'}])
    assert caught.value.code == 'model_task_token_budget_exceeded' and len(sent) == 1


def test_deadline_expiring_during_reservation_does_not_send_or_charge(model_db, monkeypatch):
    from app.db.model_call import ModelCall, ModelQuotaBucket
    from app.services.model_governance import model_call_context

    clock = [100.0]
    monkeypatch.setattr('time.monotonic', lambda: clock[0])
    gateway = ModelGateway(settings(model_daily_token_budget=1000), session_factory=model_db)
    reserve = gateway.accounting.reserve

    def delayed_reservation(**kwargs):
        call_id = reserve(**kwargs)
        # The database admitted this call, but its lock/commit wait exhausted
        # the caller's deadline before the provider request was sent.
        clock[0] += 2
        return call_id

    sent = []
    monkeypatch.setattr(gateway.accounting, 'reserve', delayed_reservation)
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: sent.append(a[0]) or response())
    with model_call_context(task_id='expired-admission', deadline_seconds=1), pytest.raises(ModelGatewayError) as caught:
        gateway.chat(messages=[{'role': 'user', 'content': 'hello'}])

    assert caught.value.code == 'model_deadline_exceeded'
    assert caught.value.attempts == 0
    assert not sent
    with model_db() as db:
        call = db.scalar(select(ModelCall))
        assert call.status == 'failed' and call.error_code == 'model_deadline_exceeded'
        assert call.reserved_tokens > 0
        assert call.usage_known and call.total_tokens == 0
        assert call.charged_tokens == 0 and call.charged_cost == Decimal(0)
        assert all(bucket.charged_tokens == 0 and bucket.charged_cost == 0
                   for bucket in db.scalars(select(ModelQuotaBucket)))
