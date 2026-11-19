from __future__ import annotations

from sqlalchemy import event
import pytest
from redis.exceptions import RedisError

from app.db.base import Base
from app.db.models import CodeAgentTaskCheckpoint, CodeAgentTaskEvent, CodeAgentToolCall, CodeAgentAuditOutbox, ChatMessage
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from test_codeagent_durable_execution import durable_task, ScriptedModel, SourceProvider, model_tool, model_finish


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


@pytest.mark.parametrize("requires_approval", [False, True])
def test_budget_gate_checkpoint_failure_rolls_back_ledger(durable_task, monkeypatch, bound_test_runtime, requires_approval):
    from app.services import codeagent_tool_gateway as gateway_module
    from app.services.codeagent_budget_ledger import BudgetCheck, BudgetUsage
    db, task, request = durable_task
    monkeypatch.setattr(bound_test_runtime.settings, "codeagent_budgets_enabled", True)
    usage = BudgetUsage("searches", 1, 1, 1, "count", "task", "require_approval" if requires_approval else "deny")
    check = BudgetCheck(False, requires_approval, (usage,), (usage,), "test", False)
    monkeypatch.setattr(gateway_module, "evaluate_and_consume_budget", lambda *args, **kwargs: check)
    def reject(mapper, connection, row):
        if row.state.get("phase") in {"waiting_confirmation", "tool_observed"}:
            raise RuntimeError("budget checkpoint failed")
    event.listen(CodeAgentTaskCheckpoint, "before_insert", reject)
    try:
        with pytest.raises(RuntimeError, match="budget checkpoint"):
            AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=lambda *args: pytest.fail("Budget bypass")),
                         model=ScriptedModel([model_tool()])).execute(request)
    finally:
        event.remove(CodeAgentTaskCheckpoint, "before_insert", reject)
        db.rollback()
    assert db.query(CodeAgentToolCall).count() == 0
    db.refresh(task)
    assert task.status == "running"


def test_model_decision_event_failure_rolls_back_its_checkpoint(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    def reject(mapper, connection, row):
        if row.event == "model_decision":
            raise RuntimeError("event persistence failed")
    event.listen(CodeAgentTaskEvent, "before_insert", reject)
    try:
        with pytest.raises(RuntimeError, match="event persistence"):
            AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                         model=ScriptedModel([model_tool(), model_finish()])).execute(request)
    finally:
        event.remove(CodeAgentTaskEvent, "before_insert", reject)
        db.rollback()
    checkpoints = db.query(CodeAgentTaskCheckpoint).all()
    assert len(checkpoints) == 1 and checkpoints[0].state['phase'] == 'initialized'
    assert checkpoints[0].state['pending_decision'] is None
    assert checkpoints[0].state['dynamic_decisions'] == []
    assert db.query(CodeAgentToolCall).count() == 0
    assert db.query(CodeAgentAuditOutbox).count() == 0
    assert provider.calls == 0


def test_tool_intent_checkpoint_failure_prevents_provider_execution(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    def reject(mapper, connection, row):
        if row.state.get("phase") == "tool_executing":
            raise RuntimeError("intent checkpoint failed")
    event.listen(CodeAgentTaskCheckpoint, "before_insert", reject)
    try:
        with pytest.raises(RuntimeError, match="intent checkpoint"):
            AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                         model=ScriptedModel([model_tool(), model_finish()])).execute(request)
    finally:
        event.remove(CodeAgentTaskCheckpoint, "before_insert", reject)
        db.rollback()
    assert provider.calls == 0
    assert db.query(CodeAgentToolCall).filter_by(status="executing").count() == 0


def test_tool_result_checkpoint_failure_rolls_back_result_and_execution_audit(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    def reject(mapper, connection, row):
        if row.state.get("phase") == "tool_observed":
            raise RuntimeError("result checkpoint failed")
    event.listen(CodeAgentTaskCheckpoint, "before_insert", reject)
    try:
        with pytest.raises(RuntimeError, match="result checkpoint"):
            AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                         model=ScriptedModel([model_tool(), model_finish()])).execute(request)
    finally:
        event.remove(CodeAgentTaskCheckpoint, "before_insert", reject)
        db.rollback()
    ledger = db.query(CodeAgentToolCall).one()
    assert ledger.status == "executing"
    assert ledger.result_summary == {}
    assert db.query(CodeAgentAuditOutbox).filter_by(event_type="tool_execution.completed").count() == 0
    assert db.query(CodeAgentTaskEvent).filter_by(event="tool_call_completed").count() == 0
    assert provider.calls == 1


def test_terminal_event_failure_rolls_back_task_result_and_assistant_message(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    def reject(mapper, connection, row):
        if row.event == "completed":
            raise RuntimeError("terminal event failed")
    event.listen(CodeAgentTaskEvent, "before_insert", reject)
    try:
        with pytest.raises(RuntimeError, match="terminal event"):
            AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                         model=ScriptedModel([model_tool(), model_finish()])).execute(request)
    finally:
        event.remove(CodeAgentTaskEvent, "before_insert", reject)
        db.rollback()
    db.refresh(task)
    assert task.status == "running"
    assert task.final_report == ""
    assert db.query(ChatMessage).filter_by(role="assistant").count() == 0
    assert not any(row.state.get("phase") == "terminal" for row in db.query(CodeAgentTaskCheckpoint))


def test_redis_outage_leaves_task_queued_and_dispatch_intent_retryable(durable_task, monkeypatch):
    from app.api.routes import code_agent
    db, task, request = durable_task
    def unavailable(*args, **kwargs):
        raise RedisError("queue unavailable")
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", unavailable)
    response = code_agent.queue_codeagent_task(
        code_agent.CodeAgentTaskRequest(query="New durable task", session_id=task.session_id),
        current_user={"username": "alice", "role": "developer", "tenant_id": "tenant-a", "permission_tags": ["public"]},
        db=db,
    )
    from app.db.models import CodeAgentTaskDispatchOutbox
    assert response["task"]["status"] == "queued"
    assert db.query(CodeAgentTaskDispatchOutbox).filter_by(task_id=response["task"]["task_id"], status="pending").count() == 1


def test_task_creation_dispatch_failure_rolls_back_task_and_audit(durable_task):
    from app.db.models import CodeAgentTask, CodeAgentTaskDispatchOutbox
    from app.services.persistence import create_codeagent_task
    db, task, request = durable_task
    count = db.query(CodeAgentTask).count()
    def reject(mapper, connection, row):
        raise RuntimeError("outbox persistence failed")
    event.listen(CodeAgentTaskDispatchOutbox, "before_insert", reject)
    try:
        with pytest.raises(RuntimeError, match="outbox persistence"):
            create_codeagent_task(db, task.session_id, "alice", "New task", tenant_id="tenant-a", permission_tags=["public"])
    finally:
        event.remove(CodeAgentTaskDispatchOutbox, "before_insert", reject)
        db.rollback()
    assert db.query(CodeAgentTask).count() == count
    assert db.query(CodeAgentTaskEvent).count() == 0
    assert db.query(CodeAgentAuditOutbox).count() == 0


def test_confirmation_dispatch_failure_preserves_approval_token_and_waiting_state(bound_test_runtime, monkeypatch):
    from app.api.routes import code_agent
    from app.db.models import CodeAgentTaskDispatchOutbox
    from app.services.codeagent_confirmation import issue_confirmation_token
    from test_codeagent_confirmation import _make_waiting_call

    Base.metadata.create_all(bound_test_runtime.engine)
    with bound_test_runtime.session_factory() as db:
        task, call = _make_waiting_call(db)
        token = issue_confirmation_token(db, call, bound_test_runtime.settings.codeagent_confirmation_secret, 300)
        task.status = "waiting_confirmation"
        db.commit()
        expected_hash = call.confirmation_token_hash
        initial_audits = db.query(CodeAgentAuditOutbox).count()
        monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: pytest.fail("Uncommitted approval dispatched"))
        def reject(mapper, connection, row):
            raise RuntimeError("approval outbox failed")
        event.listen(CodeAgentTaskDispatchOutbox, "before_insert", reject)
        try:
            with pytest.raises(RuntimeError, match="approval outbox"):
                code_agent.confirm_codeagent_tool_call(task.id,
                    code_agent.ConfirmToolCallRequest(tool_call_id=call.tool_call_id, decision="approve", confirmation_token=token),
                    current_user={"username": "alice", "role": "developer", "tenant_id": "tenant-a",
                                  "permission_tags": ["public", "runtime:read"]}, db=db)
        finally:
            event.remove(CodeAgentTaskDispatchOutbox, "before_insert", reject)
            db.rollback()
        db.refresh(task)
        db.refresh(call)
        assert task.status == call.status == "waiting_confirmation"
        assert call.confirmation_token_hash == expected_hash
        assert db.query(CodeAgentTaskDispatchOutbox).count() == 0
        assert db.query(CodeAgentTaskEvent).count() == 0
        assert db.query(CodeAgentAuditOutbox).count() == initial_audits
