from __future__ import annotations

from dataclasses import dataclass

import pytest

from app.core.config import Settings
from app.services.codeagent_agent_runtime import AgentRunRequest, AgentRuntime
from app.services.codeagent_tool_gateway import ToolObservation
from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall


REQUEST = AgentRunRequest(
    task_id="task-1",
    session_id="session-1",
    tenant_id="tenant-a",
    permission_tags=("public",),
    query="Inspect Index and verify the source.",
    requested_by="alice",
    user_role="developer",
    agent_name="general",
)


def tool_call(call_id: str, name: str, arguments: dict[str, object]) -> ModelAgentResponse:
    return ModelAgentResponse(
        decision=AgentDecision(
            action="call_tool",
            reason_codes=("NEED_TOOL",),
            evidence_refs=(),
            decision_summary=f"Need {name}.",
            tool_call=ModelToolCall(id=call_id, name=name, arguments=arguments),
            final_answer=None,
        ),
        model="fake",
        raw={},
    )


def finish(
    *,
    reason_codes=("SOURCE_VERIFIED",),
    answer="verified",
    evidence_refs=("tool:call-2",),
) -> ModelAgentResponse:
    return ModelAgentResponse(
        decision=AgentDecision(
            action="finish",
            reason_codes=tuple(reason_codes),
            evidence_refs=tuple(evidence_refs),
            decision_summary="Evidence is sufficient.",
            tool_call=None,
            final_answer=answer,
        ),
        model="fake",
        raw={},
    )


class FakeModel:
    def __init__(self, responses, *, clock=None):
        self.responses = list(responses)
        self.messages = []
        self.clock = clock

    def chat_with_tools(self, *, messages, tools, model=None):
        self.messages.append(messages)
        if self.clock is not None:
            self.clock.value += 2.0
        return self.responses.pop(0)


class RecordingGateway:
    def __init__(self, statuses=None):
        self.calls = []
        self.statuses = list(statuses or [])

    def execute(self, request):
        self.calls.append(request)
        status = self.statuses.pop(0) if self.statuses else "succeeded"
        return ToolObservation(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            status=status,
            permission_action="deny" if status == "permission_denied" else "allow",
            requires_human_confirm=False,
            result={"summary": f"observed {request.tool_name}", "path": "app/main.py"},
            error_code="POLICY_DENY" if status == "permission_denied" else None,
            reason="test policy",
        )


def test_dynamic_loop_changes_next_action_after_observation() -> None:
    model = FakeModel(
        [
            tool_call("call-1", "grep_search_pattern", {"pattern": "Index"}),
            tool_call(
                "call-2",
                "view_source_code",
                {"file_path": "app/main.py", "line_start": 1, "line_end": 40},
            ),
            finish(),
        ]
    )
    gateway = RecordingGateway()

    result = AgentRuntime(model=model, gateway=gateway).execute(REQUEST)

    assert [call.tool_name for call in gateway.calls] == [
        "grep_search_pattern",
        "view_source_code",
    ]
    assert "observed grep_search_pattern" in model.messages[1][-1]["content"]
    assert result.stop_reason == "completed"
    assert result.final_report == "verified"


@dataclass
class FakeClock:
    value: float = 0.0

    def __call__(self) -> float:
        return self.value


def test_dynamic_loop_enforces_turn_and_total_deadline_budgets() -> None:
    repeated = [tool_call(f"call-{index}", "grep_search_pattern", {"pattern": str(index)}) for index in range(4)]
    turn_result = AgentRuntime(
        model=FakeModel(repeated),
        gateway=RecordingGateway(),
        max_turns=2,
    ).execute(REQUEST)
    clock = FakeClock()
    deadline_result = AgentRuntime(
        model=FakeModel([tool_call("call-a", "grep_search_pattern", {"pattern": "x"})], clock=clock),
        gateway=RecordingGateway(),
        total_timeout_seconds=1,
        clock=clock,
    ).execute(REQUEST)

    assert turn_result.stop_reason == "max_turns"
    assert deadline_result.stop_reason == "deadline_exceeded"


def test_dynamic_loop_enforces_single_model_timeout() -> None:
    clock = FakeClock()
    result = AgentRuntime(
        model=FakeModel(
            [finish(reason_codes=("DIRECT_ANSWER",), evidence_refs=())],
            clock=clock,
        ),
        gateway=RecordingGateway(),
        total_timeout_seconds=10,
        model_timeout_seconds=1,
        clock=clock,
    ).execute(REQUEST)

    assert result.stop_reason == "model_timeout"


@pytest.mark.parametrize(
    ("responses", "expected_reason"),
    [
        ([tool_call("call-1", "", {})], "invalid_model_output"),
        (
            [
                tool_call("call-1", "grep_search_pattern", {"pattern": "x"}),
                tool_call("call-2", "grep_search_pattern", {"pattern": "x"}),
            ],
            "duplicate_tool_call",
        ),
        ([finish(reason_codes=("TOOL_EXECUTED",))], "claim_without_observation"),
    ],
)
def test_dynamic_loop_rejects_invalid_or_unsafe_model_decisions(responses, expected_reason) -> None:
    result = AgentRuntime(model=FakeModel(responses), gateway=RecordingGateway()).execute(REQUEST)

    assert result.stop_reason == expected_reason


def test_dynamic_loop_stops_when_gateway_denies_model_requested_tool() -> None:
    gateway = RecordingGateway(statuses=["permission_denied"])
    result = AgentRuntime(
        model=FakeModel([tool_call("call-1", "readonly_sql_query", {"sql": "select 1"})]),
        gateway=gateway,
    ).execute(REQUEST)

    assert result.stop_reason == "permission_denied"
    assert len(gateway.calls) == 1


def test_dynamic_loop_bounds_context_and_large_observations() -> None:
    class LargeGateway(RecordingGateway):
        def execute(self, request):
            observation = super().execute(request)
            return ToolObservation(
                **{
                    **observation.__dict__,
                    "result": {"summary": "large", "blob": "z" * 10000},
                }
            )

    class BudgetCheckingModel(FakeModel):
        def chat_with_tools(self, *, messages, tools, model=None):
            assert sum(len(str(item.get("content") or "")) for item in messages) <= 1024
            return super().chat_with_tools(messages=messages, tools=tools, model=model)

    request = AgentRunRequest(**{**REQUEST.__dict__, "query": "x" * 5000})
    model = BudgetCheckingModel(
        [
            tool_call("call-1", "grep_search_pattern", {"pattern": "x"}),
            finish(evidence_refs=("tool:call-1",)),
        ]
    )
    result = AgentRuntime(
        model=model,
        gateway=LargeGateway(),
        settings=Settings(
            codeagent_agent_context_budget_tokens=256,
            codeagent_max_observation_bytes=1024,
        ),
    ).execute(request)

    assert result.stop_reason == "completed"
    assert '"result_truncated": true' in model.messages[1][-1]["content"]


def test_dynamic_loop_ask_is_persisted_and_resumes_with_canonical_call_id(monkeypatch) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.base import Base
    from app.db.models import ChatSession, CodeAgentTask, CodeAgentTaskCheckpoint
    from app.services.codeagent_mcp_tools import MCPToolResult
    from app.services.codeagent_tool_gateway import ToolPolicyGateway

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="inspect trace",
        agent_name="general",
        tenant_id="tenant-a",
        permission_tags=["public", "runtime:read"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    mcp_calls: list[str] = []
    gateway = ToolPolicyGateway(
        db=db,
        mcp_call=lambda name, args: (
            mcp_calls.append(name)
            or MCPToolResult(name, args, "success", {"summary": "must wait"})
        ),
    )
    request = AgentRunRequest(
        task_id=task.id,
        session_id=task.session_id,
        tenant_id=task.tenant_id,
        permission_tags=tuple(task.permission_tags),
        query=task.topic,
        requested_by=task.requested_by,
        user_role="developer",
        agent_name=task.agent_name,
    )
    waiting_events = list(AgentRuntime(
        model=FakeModel(
            [tool_call("call-log", "log_query", {"trace_id": "trace-1", "limit": 20})]
        ),
        gateway=gateway,
    ).run(request))
    waiting = waiting_events[-1]

    assert waiting.payload["stop_reason"] == "waiting_confirmation"
    assert task.status == "waiting_confirmation"
    assert db.query(CodeAgentTaskCheckpoint).filter_by(task_id=task.id).count() == 1
    assert mcp_calls == []

    from app.api.routes.code_agent import ConfirmToolCallRequest, confirm_codeagent_tool_call

    monkeypatch.setattr(
        "app.api.routes.code_agent.enqueue_codeagent_task",
        lambda task_id, reason: "2-0",
    )
    confirm_codeagent_tool_call(
        task.id,
        ConfirmToolCallRequest(
            tool_call_id=str(waiting.payload["tool_call_id"]),
            decision="approve",
            confirmation_token=str(waiting.payload["confirmation_token"]),
        ),
        current_user={
            "username": "alice",
            "role": "developer",
            "tenant_id": "tenant-a",
            "permission_tags": ["public", "runtime:read"],
        },
        db=db,
    )
    resumed = AgentRuntime(
        model=FakeModel(
            [
                tool_call(
                    "different-model-id",
                    "log_query",
                    {"trace_id": "trace-1", "limit": 20},
                ),
                finish(evidence_refs=("tool:different-model-id",)),
            ]
        ),
        gateway=ToolPolicyGateway(db=db, mcp_call=gateway.mcp_call),
    ).execute(request)

    assert resumed.stop_reason == "completed"
    assert mcp_calls == ["log_query"]


def test_dynamic_runtime_never_falls_back_to_fixed_actions(monkeypatch) -> None:
    from app.services import codeagent_plan_executor

    monkeypatch.setattr(
        codeagent_plan_executor,
        "_actions_for_step",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("fixed path used")),
    )
    result = AgentRuntime(
        model=FakeModel([finish(reason_codes=("DIRECT_ANSWER",), evidence_refs=())]),
        gateway=RecordingGateway(),
    ).execute(REQUEST)

    assert result.stop_reason == "completed"


def test_new_tasks_are_pinned_to_dynamic_runtime_only_when_flag_is_enabled(monkeypatch) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.api.routes.code_agent import CodeAgentTaskRequest, queue_codeagent_task
    from app.db.base import Base
    from app.db.models import CodeAgentTask

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    monkeypatch.setattr(
        "app.api.routes.code_agent.get_settings",
        lambda: Settings(codeagent_dynamic_loop_enabled=True),
    )
    monkeypatch.setattr(
        "app.api.routes.code_agent.enqueue_codeagent_task",
        lambda *args, **kwargs: "1-0",
    )

    queue_codeagent_task(
        CodeAgentTaskRequest(query="inspect Index", agent="general"),
        current_user={
            "username": "alice",
            "role": "developer",
            "tenant_id": "tenant-a",
            "permission_tags": ["public"],
        },
        db=db,
    )

    assert db.query(CodeAgentTask).one().runtime_version == "dynamic-agent-v1"
