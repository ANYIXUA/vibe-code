from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.runtime import bind_runtime
from app.db.models import ChatSession, CodeAgentTask, CodeAgentToolCall, UserAccount
from app.db.models import CodeAgentTaskCheckpoint
from app.services.codeagent_agent_runtime import AgentRunRequest, AgentRuntime
from app.services.codeagent_confirmation import (
    InvalidConfirmationToken,
    create_confirmation_token,
    validate_confirmation_token,
)
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_mcp_tools import execute_mcp_tool
from app.services.codeagent_tool_gateway import ToolCallContext, ToolCallRequest, ToolPolicyGateway
from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall
from app.services.task_queue import CodeAgentQueueMessage


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


def _make_waiting_call(db):
    user = UserAccount(
        username="alice",
        password_hash="hash",
        role="developer",
        tenant_id="tenant-a",
        permission_tags=["public", "runtime:read"],
    )
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add_all([user, session])
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="trace-1 log query",
        agent_name="general",
        tenant_id="tenant-a",
        permission_tags=["public", "runtime:read"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    gateway = ToolPolicyGateway(
        db=db,
        mcp_call=lambda name, args: MCPToolResult(name, args, "success", {"summary": "ok"}),
    )
    observation = gateway.execute(
        ToolCallRequest(
            tool_call_id="call-ask",
            context=ToolCallContext(
                task_id=task.id,
                session_id=task.session_id,
                tenant_id=task.tenant_id,
                permission_tags=tuple(task.permission_tags),
                requested_by=task.requested_by,
                user_role="developer",
                agent_name=task.agent_name,
            ),
            tool_name="log_query",
            arguments={"trace_id": "trace-1", "limit": 20},
        )
    )
    assert observation.status == "waiting_confirmation"
    return task, db.query(CodeAgentToolCall).one()


def test_confirmation_token_is_bound_to_actor_and_arguments(postgres_test_session) -> None:
    db = postgres_test_session
    _, call = _make_waiting_call(db)
    now = datetime(2026, 7, 11, tzinfo=timezone.utc)
    token = create_confirmation_token(call, "s" * 32, 300, now=now)

    claims = validate_confirmation_token(token, call, "alice", "s" * 32, now=now)
    changed_call = SimpleNamespace(**{key: getattr(call, key) for key in (
        "tenant_id", "task_id", "tool_call_id", "requested_by", "arguments_hash"
    )})
    changed_call.arguments_hash = "changed-hash"

    assert claims.tool_call_id == call.tool_call_id
    with pytest.raises(InvalidConfirmationToken):
        validate_confirmation_token(token, changed_call, "alice", "s" * 32, now=now)
    with pytest.raises(InvalidConfirmationToken):
        validate_confirmation_token(token, call, "bob", "s" * 32, now=now)


def test_expired_confirmation_token_is_rejected(postgres_test_session) -> None:
    db = postgres_test_session
    _, call = _make_waiting_call(db)
    now = datetime(2026, 7, 11, tzinfo=timezone.utc)
    token = create_confirmation_token(call, "s" * 32, 60, now=now)

    with pytest.raises(InvalidConfirmationToken):
        validate_confirmation_token(
            token,
            call,
            "alice",
            "s" * 32,
            now=now + timedelta(seconds=61),
        )


def test_waiting_confirmation_is_not_retried_or_dead_lettered(
    monkeypatch,
    bound_test_runtime,
    postgres_test_session,
) -> None:
    from app.services.codeagent_agent_runtime import AgentEvent
    from app.workers import codeagent_worker

    db = postgres_test_session
    factory = sessionmaker(bind=db.get_bind(), autoflush=False, autocommit=False)
    task, _ = _make_waiting_call(db)

    class WaitingRuntime:
        def __init__(self, **kwargs):
            pass

        def run(self, request):
            yield AgentEvent("workflow_started", "workflow", "started", {})
            yield AgentEvent(
                "human_confirm_required",
                "planner",
                "waiting",
                {
                    "stop_reason": "waiting_confirmation",
                    "result": {"status": "human_confirm_required", "final_report": ""},
                    "tool_call_id": "call-ask",
                },
            )

    monkeypatch.setattr(codeagent_worker, "AgentRuntime", WaitingRuntime)
    monkeypatch.setattr(
        codeagent_worker,
        "_schedule_retry_or_dead_letter",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not retry")),
    )

    runtime = replace(bound_test_runtime, session_factory=factory)
    with bind_runtime(runtime):
        processed = codeagent_worker.process_queue_message(
            CodeAgentQueueMessage(message_id="1-0", task_id=task.id, source="test")
        )
    with factory() as verify:
        persisted = verify.query(CodeAgentTask).filter(CodeAgentTask.id == task.id).one()
        assert processed is True
        assert persisted.status == "waiting_confirmation"
        assert persisted.retry_count == 0
        assert persisted.next_retry_at is None


@pytest.mark.parametrize(
    "stop_reason",
    ["permission_denied", "unsupported_runtime_version"],
)
def test_governed_failure_is_terminal_without_retry_or_dead_letter(
    monkeypatch,
    stop_reason: str,
    bound_test_runtime,
    postgres_test_session,
) -> None:
    from app.services.codeagent_agent_runtime import AgentEvent
    from app.workers import codeagent_worker

    db = postgres_test_session
    factory = sessionmaker(bind=db.get_bind(), autoflush=False, autocommit=False)
    user = UserAccount(
        username="reviewer-user",
        password_hash="hash",
        role="auditor",
        tenant_id="tenant-a",
        permission_tags=["public"],
    )
    session = ChatSession(owner_username=user.username, tenant_id=user.tenant_id)
    db.add_all([user, session])
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by=user.username,
        topic="attempt a denied readonly SQL call",
        agent_name="reviewer",
        tenant_id=user.tenant_id,
        permission_tags=list(user.permission_tags),
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    class DeniedRuntime:
        def __init__(self, **kwargs):
            pass

        def run(self, request):
            yield AgentEvent("workflow_started", "workflow", "started", {})
            yield AgentEvent(
                "failed",
                "agent_runtime",
                "denied",
                {
                    "stop_reason": stop_reason,
                    "error": f"Dynamic Agent stopped: {stop_reason}.",
                },
            )

    monkeypatch.setattr(codeagent_worker, "AgentRuntime", DeniedRuntime)
    monkeypatch.setattr(
        codeagent_worker,
        "_schedule_retry_or_dead_letter",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not retry")),
    )

    runtime = replace(bound_test_runtime, session_factory=factory)
    with bind_runtime(runtime):
        processed = codeagent_worker.process_queue_message(
            CodeAgentQueueMessage(message_id="deny-1", task_id=task.id, source="test")
        )
    with factory() as verify:
        persisted = verify.query(CodeAgentTask).filter(CodeAgentTask.id == task.id).one()
        assert processed is True
        assert persisted.status == "failed"
        assert persisted.retry_count == 0
        assert persisted.next_retry_at is None
        assert persisted.last_error == f"Dynamic Agent stopped: {stop_reason}."


@pytest.mark.parametrize(
    ("decision", "expected_sql_calls"),
    [("approve", 1), ("reject", 0)],
)
def test_runtime_persists_checkpoint_and_resumes_confirmed_call_once(
    monkeypatch,
    decision: str,
    expected_sql_calls: int,
    postgres_test_session,
) -> None:
    from app.api.routes.code_agent import ConfirmToolCallRequest, confirm_codeagent_tool_call
    from app.workers.codeagent_worker import _run_workflow_with_event_persistence

    db = postgres_test_session
    user = UserAccount(
        username="dba-user",
        password_hash="hash",
        role="dba",
        tenant_id="tenant-a",
        permission_tags=["public", "database:read"],
    )
    session = ChatSession(owner_username=user.username, tenant_id=user.tenant_id)
    db.add_all([user, session])
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by=user.username,
        topic=(
            "select id username from user_accounts readonly sql evidence "
            "codeagent_tool_runtime sql_tool_policy"
        ),
        agent_name="sql_analyst",
        tenant_id=user.tenant_id,
        permission_tags=list(user.permission_tags),
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    sql_calls: list[dict[str, object]] = []

    def fake_mcp(tool_name: str, arguments: dict[str, object]) -> MCPToolResult:
        if tool_name == "readonly_sql_query":
            sql_calls.append(dict(arguments))
            return MCPToolResult(
                tool_name=tool_name,
                payload=arguments,
                status="success",
                result={"status": "success", "summary": "approved sql executed"},
            )
        return execute_mcp_tool(tool_name, arguments)

    request = AgentRunRequest(
        task_id=task.id,
        session_id=task.session_id,
        tenant_id=task.tenant_id,
        permission_tags=tuple(task.permission_tags),
        query=task.topic,
        requested_by=task.requested_by,
        user_role=user.role,
        agent_name=task.agent_name,
    )
    sql_arguments = {
        "sql": "select id, username from user_accounts",
        "max_rows": 100,
    }

    def sql_tool_decision() -> ModelAgentResponse:
        return ModelAgentResponse(
            decision=AgentDecision(
                action="call_tool",
                reason_codes=("NEED_SQL_EVIDENCE",),
                evidence_refs=(),
                decision_summary="Need governed readonly SQL evidence.",
                tool_call=ModelToolCall(
                    id="model-call-sql",
                    name="readonly_sql_query",
                    arguments=dict(sql_arguments),
                ),
                final_answer=None,
            ),
            model="fake",
            raw={},
        )

    def finish_decision() -> ModelAgentResponse:
        return ModelAgentResponse(
            decision=AgentDecision(
                action="finish",
                reason_codes=("TOOL_SUCCESS",),
                evidence_refs=("tool:model-call-sql",),
                decision_summary="The governed observation is sufficient.",
                tool_call=None,
                final_answer="The approved readonly SQL call completed.",
            ),
            model="fake",
            raw={},
        )

    class SequenceModel:
        def __init__(self, responses):
            self.responses = list(responses)

        def chat_with_tools(self, *, messages, tools, model=None):
            return self.responses.pop(0)

    first_result = _run_workflow_with_event_persistence(
        db,
        task,
        required_claim_id=None,
        runtime=AgentRuntime(
            model=SequenceModel([sql_tool_decision()]),
            gateway=ToolPolicyGateway(db=db, mcp_call=fake_mcp),
        ),
    )
    from app.db.models import CodeAgentTaskEvent

    pending_record = (
        db.query(CodeAgentTaskEvent)
        .filter_by(task_id=task.id, event="human_confirm_required")
        .one()
    )
    pending_event = pending_record.payload
    pending_call = db.query(CodeAgentToolCall).filter_by(status="waiting_confirmation").one()

    assert first_result["stop_reason"] == "waiting_confirmation"
    assert pending_event["tool_call_id"] == pending_call.tool_call_id
    assert pending_call.confirmation_token_hash
    assert task.status == "waiting_confirmation"
    phases = [row.state['phase'] for row in db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id)
              .order_by(CodeAgentTaskCheckpoint.checkpoint_version)]
    assert phases == ['initialized', 'model_decided', 'waiting_confirmation']
    assert sql_calls == []

    monkeypatch.setattr(
        "app.api.routes.code_agent.enqueue_codeagent_task",
        lambda task_id, reason: "2-0",
    )
    confirm_codeagent_tool_call(
        task.id,
        ConfirmToolCallRequest(
            tool_call_id=pending_call.tool_call_id,
            decision=decision,
            confirmation_token=str(pending_event["confirmation_token"]),
        ),
        current_user={
            "username": user.username,
            "role": user.role,
            "tenant_id": user.tenant_id,
            "permission_tags": list(user.permission_tags),
        },
        db=db,
    )

    resumed = _run_workflow_with_event_persistence(
        db,
        task,
        required_claim_id=None,
        runtime=AgentRuntime(
            model=SequenceModel([finish_decision()]),
            gateway=ToolPolicyGateway(db=db, mcp_call=fake_mcp),
        ),
    )
    replayed = AgentRuntime(
        model=SequenceModel([finish_decision()]),
        gateway=ToolPolicyGateway(db=db, mcp_call=fake_mcp),
    )
    replayed = replayed.execute(request)

    assert resumed["stop_reason"] == "completed"
    assert replayed.stop_reason == "completed"
    assert len(sql_calls) == expected_sql_calls
    if decision == "approve":
        assert sql_calls[0]["human_confirmed"] is True
    expected_status = "succeeded" if decision == "approve" else "canceled"
    assert (
        db.query(CodeAgentToolCall)
        .filter_by(tool_call_id=pending_call.tool_call_id)
        .one()
        .status
        == expected_status
    )
