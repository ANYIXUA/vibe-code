from dataclasses import replace
from datetime import timedelta

import pytest

from app.core.runtime import bind_runtime
from app.db.base import Base
from app.db.models import CodeAgentTask, CodeAgentTaskEvent
from app.services import persistence
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.task_queue import CodeAgentQueueMessage
from test_codeagent_durable_execution import durable_task, ScriptedModel, SourceProvider, model_tool, model_finish
from test_state_transition_retry import _make_test_db, _make_task


@pytest.mark.parametrize('terminal', ['failed', 'completed', 'cancelled'])
def test_terminal_task_cannot_be_reopened_by_transition_caller(terminal):
    db = _make_test_db()
    task = _make_task(db, status=terminal)
    with pytest.raises((ValueError, persistence.TaskStateConflict)):
        persistence.transition_codeagent_task(db, task.id, expected_version=0,
            allowed_statuses={terminal}, next_status='queued', updates={})
    db.expire_all()
    assert db.get(CodeAgentTask, task.id).status == terminal


def test_stale_recovery_respects_retry_budget(bound_test_runtime, monkeypatch):
    from app.workers import codeagent_worker as worker
    Base.metadata.create_all(bound_test_runtime.engine)
    with bound_test_runtime.session_factory() as db:
        task = _make_task(db, status='running')
        task.execution_claim_id = 'lost-worker'
        task.retry_count = bound_test_runtime.settings.codeagent_max_retries
        task.updated_at = persistence.utc_now() - timedelta(days=1)
        db.commit()
        task_id = task.id
    sent = []
    monkeypatch.setattr(worker, 'enqueue_codeagent_task', lambda *a, **k: sent.append(a))
    monkeypatch.setattr(worker, 'push_codeagent_task_to_dlq', lambda *a, **k: None)
    worker._recover_stale_tasks()
    with bound_test_runtime.session_factory() as db:
        task = db.get(CodeAgentTask, task_id)
        assert task.status == 'failed'
        assert task.retry_count == bound_test_runtime.settings.codeagent_max_retries
    assert sent == []


def test_live_lease_wins_over_old_updated_at(bound_test_runtime):
    db = _make_test_db()
    task = _make_task(db, status='running')
    task.updated_at = persistence.utc_now() - timedelta(days=1)
    task.lease_expires_at = persistence.utc_now() + timedelta(minutes=1)
    db.commit()
    assert persistence.list_stale_running_tasks(db, 30, 10) == []


def test_heartbeat_is_claim_bound_and_does_not_change_task_version(bound_test_runtime):
    db = _make_test_db()
    task = _make_task(db, status='running')
    task.execution_claim_id = 'current-owner'
    db.commit()
    renew = getattr(persistence, 'renew_codeagent_task_lease', None)
    assert callable(renew), 'lease renewal must be a separate claim-bound operation'
    assert not renew(db, task.id, 'old-owner', 30)
    assert renew(db, task.id, 'current-owner', 30)
    db.refresh(task)
    assert task.state_version == 0
    assert task.heartbeat_at is not None and task.lease_expires_at > task.heartbeat_at


@pytest.mark.parametrize('initial', ['queued', 'waiting_confirmation'])
def test_idle_task_cancel_is_terminal_and_idempotent(initial):
    db = _make_test_db()
    task = _make_task(db, status=initial)
    cancel = getattr(persistence, 'request_codeagent_task_cancel', None)
    assert callable(cancel), 'task cancellation must persist an intent'
    cancel(db, task)
    cancel(db, task)
    db.refresh(task)
    assert task.status == 'cancelled' and task.cancel_requested_at
    assert db.query(CodeAgentTaskEvent).filter_by(task_id=task.id, event='task_cancelled').count() == 1


def test_cancel_during_model_prevents_following_tool(durable_task):
    db, task, request = durable_task
    cancel = getattr(persistence, 'request_codeagent_task_cancel', None)
    assert callable(cancel)
    class CancelingModel:
        def chat_with_tools(self, **kwargs):
            cancel(db, task)
            return model_tool()
    provider = SourceProvider()
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=CancelingModel()).execute(request)
    assert result.stop_reason == 'cancelled'
    assert provider.calls == 0
    db.refresh(task)
    assert task.status == 'cancelled'


def test_cancel_during_tool_retains_provider_fact_and_stops_next_model(durable_task):
    from app.db.models import CodeAgentToolCall
    db, task, request = durable_task
    cancel = getattr(persistence, 'request_codeagent_task_cancel', None)
    assert callable(cancel)
    provider = SourceProvider()
    def canceling_provider(name, arguments):
        cancel(db, task)
        return provider(name, arguments)
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=canceling_provider),
        model=ScriptedModel([model_tool()])).execute(request)
    assert result.stop_reason == 'cancelled'
    assert provider.calls == 1
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id, status='succeeded').count() == 1
    db.refresh(task)
    assert task.status == 'cancelled'


def test_cancel_route_enforces_owner_and_tenant(durable_task):
    from app.api.routes import code_agent
    db, task, request = durable_task
    route = getattr(code_agent, 'cancel_codeagent_task_request', None)
    assert callable(route)
    for user in ({'username': 'mallory', 'tenant_id': task.tenant_id},
                 {'username': 'alice', 'tenant_id': 'other-tenant'}):
        with pytest.raises(Exception) as exc:
            route(task.id, current_user=user, db=db)
        assert exc.value.status_code == 404
    result = route(task.id, current_user={'username': 'alice', 'tenant_id': task.tenant_id}, db=db)
    assert result['task']['cancel_requested_at']
    assert result['task']['status'] == 'running'


def test_worker_stale_message_at_budget_does_not_start_execution(bound_test_runtime, monkeypatch):
    from app.workers import codeagent_worker as worker
    Base.metadata.create_all(bound_test_runtime.engine)
    with bound_test_runtime.session_factory() as db:
        task = _make_task(db, status='running')
        task.execution_claim_id = 'lost-worker'
        task.retry_count = bound_test_runtime.settings.codeagent_max_retries
        task.updated_at = persistence.utc_now() - timedelta(days=1)
        db.commit()
        task_id = task.id
    monkeypatch.setattr(worker, '_run_workflow_with_event_persistence', lambda *a, **k: pytest.fail('budget exceeded'))
    monkeypatch.setattr(worker, 'push_codeagent_task_to_dlq', lambda *a, **k: (_ for _ in ()).throw(OSError('Redis offline')))
    assert worker.process_queue_message(CodeAgentQueueMessage('1-0', task_id, 'pending'))
    from app.db.models import CodeAgentTaskDispatchOutbox
    with bound_test_runtime.session_factory() as db:
        assert db.get(CodeAgentTask, task_id).status == 'failed'
        assert db.query(CodeAgentTaskDispatchOutbox).filter_by(task_id=task_id, reason='dead_letter', status='pending').count() == 1


def test_expired_worker_cannot_call_model_or_save_progress(durable_task):
    db, task, request = durable_task
    task.lease_expires_at = persistence.utc_now() - timedelta(seconds=1)
    db.commit()
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=ScriptedModel([])).execute(request)
    assert result.stop_reason == 'execution_claim_lost'


def test_heartbeat_uses_independent_session_and_stops_after_claim_replacement(tmp_path, bound_test_runtime):
    import threading
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.workers import codeagent_worker as worker
    engine = create_engine(f"sqlite:///{tmp_path / 'heartbeat.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        task = _make_task(db, status='running')
        task.execution_claim_id = 'owner-a'
        db.commit()
        task_id = task.id
    observed = threading.Event()
    def sessions():
        observed.set()
        return factory()
    runtime = replace(bound_test_runtime, engine=engine, session_factory=sessions)
    with bind_runtime(runtime):
        heartbeat = worker._TaskHeartbeat(task_id, 'owner-a')
        heartbeat.seconds = 0.3
        heartbeat.thread.start()
        assert observed.wait(2)
        heartbeat.close()
    with factory() as db:
        task = db.get(CodeAgentTask, task_id)
        assert task.heartbeat_at is not None
        task.execution_claim_id = 'owner-b'
        db.commit()
        old = task.heartbeat_at
        assert not persistence.renew_codeagent_task_lease(db, task_id, 'owner-a', 30)
        db.refresh(task)
        assert task.heartbeat_at == old
    assert not heartbeat.thread.is_alive()
    engine.dispose()


def test_worker_cancel_during_model_has_complete_event_history(bound_test_runtime, monkeypatch):
    from app.workers import codeagent_worker as worker
    Base.metadata.create_all(bound_test_runtime.engine)
    with bound_test_runtime.session_factory() as db:
        task = _make_task(db)
        task_id = task.id
    class CancelModel:
        def chat_with_tools(self, **kwargs):
            with bound_test_runtime.session_factory() as db:
                persistence.request_codeagent_task_cancel(db, db.get(CodeAgentTask, task_id))
            return model_finish()
    with bind_runtime(replace(bound_test_runtime, model_gateway=CancelModel())):
        assert worker.process_queue_message(CodeAgentQueueMessage('cancel-1', task_id, 'test'))
    with bound_test_runtime.session_factory() as db:
        assert db.get(CodeAgentTask, task_id).status == 'cancelled'
        events = db.query(CodeAgentTaskEvent).filter_by(task_id=task_id).order_by(CodeAgentTaskEvent.sequence).all()
        assert events[-1].event in {'task_cancelled', 'cancelled'}
        assert [e.sequence for e in events] == list(range(1, len(events) + 1))


@pytest.mark.parametrize('failure_kind', ['provider', 'unexpected'])
@pytest.mark.parametrize('exhausted', [False, True])
def test_worker_failure_after_lease_expiry_leaves_outcome_to_recovery(
        bound_test_runtime, monkeypatch, failure_kind, exhausted):
    from app.services.model_errors import ModelGatewayError
    from app.workers import codeagent_worker as worker
    Base.metadata.create_all(bound_test_runtime.engine)
    with bound_test_runtime.session_factory() as db:
        task = _make_task(db)
        task.retry_count = bound_test_runtime.settings.codeagent_max_retries if exhausted else 0
        db.commit()
        task_id = task.id
    before_expiry = []

    class ExpiringModel:
        def chat_with_tools(self, **kwargs):
            with bound_test_runtime.session_factory() as db:
                task = db.get(CodeAgentTask, task_id)
                task.lease_expires_at = persistence.utc_now() - timedelta(seconds=1)
                db.commit()
                before_expiry.extend(row.event for row in db.query(CodeAgentTaskEvent)
                    .filter_by(task_id=task_id).order_by(CodeAgentTaskEvent.sequence))
            if failure_kind == 'provider':
                raise ModelGatewayError('simulated rejection', code='model_authentication', retryable=False)
            raise RuntimeError('simulated unexpected model error')

    monkeypatch.setattr(worker, 'schedule_codeagent_task_retry', lambda *a, **k: None)
    monkeypatch.setattr(worker, 'push_codeagent_task_to_dlq', lambda *a, **k: None)
    with bind_runtime(replace(bound_test_runtime, model_gateway=ExpiringModel())):
        assert not worker.process_queue_message(CodeAgentQueueMessage('expired-1', task_id, 'test'))
    with bound_test_runtime.session_factory() as db:
        task = db.get(CodeAgentTask, task_id)
        assert task.status == 'running'
        assert [row.event for row in db.query(CodeAgentTaskEvent).filter_by(task_id=task_id)
                .order_by(CodeAgentTaskEvent.sequence)] == before_expiry
        assert worker._recover_stale_task(db, task, CodeAgentQueueMessage('recovery', task_id, 'test'))
        db.refresh(task)
        assert task.status == ('failed' if exhausted else 'queued')
        assert task.retry_count == (bound_test_runtime.settings.codeagent_max_retries if exhausted else 1)


def test_worker_does_not_persist_late_progress_after_lease_expiry(durable_task):
    from app.services.codeagent_agent_runtime import AgentEvent
    from app.workers import codeagent_worker as worker
    db, task, request = durable_task

    class ExpiringRuntime:
        def run(self, request):
            task.lease_expires_at = persistence.utc_now() - timedelta(seconds=1)
            db.commit()
            yield AgentEvent('progress', 'test', 'Late worker progress', {})

    with pytest.raises(persistence.TaskStateConflict):
        worker._run_workflow_with_event_persistence(db, task,
            required_claim_id=request.execution_claim_id, runtime=ExpiringRuntime())
    assert db.query(CodeAgentTaskEvent).filter_by(task_id=task.id, event='progress').count() == 0
