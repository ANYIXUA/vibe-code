from dataclasses import replace

import pytest

from app.core.runtime import bind_runtime
from app.db.base import Base
from app.db.models import CodeAgentTask, CodeAgentTaskEvent
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.model_gateway import ModelGatewayError
from app.services.task_queue import CodeAgentQueueMessage
from test_codeagent_durable_execution import durable_task
from test_state_transition_retry import _make_task


class FailingModel:
    def chat_with_tools(self, **kwargs):
        error = ModelGatewayError('Provider authentication rejected')
        error.code, error.retryable, error.status = 'model_authentication_failed', False, 401
        error.retry_budget_consumed = True
        error.as_payload = lambda: {'code': error.code, 'retryable': False, 'status': 401,
                                    'attempts': 1, 'retry_budget_consumed': True}
        raise error


def test_runtime_preserves_typed_model_error(durable_task):
    db, task, request = durable_task
    events = list(AgentRuntime(gateway=ToolPolicyGateway(db=db), model=FailingModel()).run(request))
    assert events[-1].payload['stop_reason'] == 'model_authentication_failed'
    assert events[-1].payload['model_error']['status'] == 401
    assert events[-1].payload['retryable'] is False


def test_worker_does_not_multiply_exhausted_provider_retries(bound_test_runtime, monkeypatch):
    from app.workers import codeagent_worker as worker
    Base.metadata.create_all(bound_test_runtime.engine)
    with bound_test_runtime.session_factory() as db:
        task = _make_task(db)
        task_id = task.id
    monkeypatch.setattr(worker, 'schedule_codeagent_task_retry', lambda *a, **k: pytest.fail('provider retry budget was exhausted'))
    runtime = replace(bound_test_runtime, model_gateway=FailingModel())
    with bind_runtime(runtime):
        assert worker.process_queue_message(CodeAgentQueueMessage('1-0', task_id, 'test'))
    with bound_test_runtime.session_factory() as db:
        assert db.get(CodeAgentTask, task_id).status == 'failed'
        assert db.get(CodeAgentTask, task_id).retry_count == 0
        attempt = db.query(CodeAgentTaskEvent).filter_by(task_id=task_id, event='attempt_failed').one()
        assert attempt.payload['model_error']['retry_budget_consumed'] is True
