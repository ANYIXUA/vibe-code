from __future__ import annotations

import json
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.core.config import Settings
from app.core.runtime import bind_runtime
from app.db.models import (
    CodeAgentAuditOutbox,
    CodeAgentTask,
    CodeAgentToolCall,
    ChatSession,
)
from app.services import deepresearch_retrieval
from app.services.codeagent_mcp_tools import MCPToolResult, execute_mcp_tool
from app.services import codeagent_tool_call_store as tool_call_store_module
from app.services import codeagent_tool_gateway as tool_gateway_module
from app.services import opencode_agent_config as opencode_agent_config_module
from app.services.codeagent_tool_call_store import (
    ToolCallCreateRequest,
    create_or_get_tool_call,
)
from app.services.codeagent_tool_gateway import (
    ToolCallContext,
    ToolCallRequest,
    ToolPolicyGateway,
)
from app.services.codeagent_rbac import clear_rbac_policy_cache
from app.services.opencode_agent_config import clear_opencode_project_config_cache
from app.services.policy_availability import (
    PolicyUnavailableError,
    policy_readiness_snapshot,
)


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


class FakeMCP:
    def __init__(self, *, status: str = "success") -> None:
        self.status = status
        self.calls: list[tuple[str, dict[str, object]]] = []

    def __call__(self, tool_name: str, arguments: dict[str, object]) -> MCPToolResult:
        self.calls.append((tool_name, dict(arguments)))
        return MCPToolResult(
            tool_name=tool_name,
            payload=dict(arguments),
            status=self.status,
            result={"status": self.status, "summary": f"{tool_name} executed"},
        )


class RecordingGraph:
    def __init__(self) -> None:
        self.states: list[dict[str, object]] = []

    def invoke(self, state: dict[str, object]) -> dict[str, object]:
        self.states.append(state)
        return state


def _make_test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _make_task(
    db,
    *,
    tenant_id: str = "tenant-a",
    permission_tags: list[str] | None = None,
) -> CodeAgentTask:
    tags = ["public"] if permission_tags is None else list(permission_tags)
    session = ChatSession(owner_username="alice", tenant_id=tenant_id)
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="gateway test",
        agent_name="general",
        tenant_id=tenant_id,
        permission_tags=tags,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _request(
    task: CodeAgentTask,
    *,
    tool_name: str = "search_code",
    arguments: dict[str, object] | None = None,
    user_role: str = "developer",
    agent_name: str = "general",
    tool_call_id: str = "call-1",
    confirmation_token: str | None = None,
) -> ToolCallRequest:
    return ToolCallRequest(
        tool_call_id=tool_call_id,
        context=ToolCallContext(
            task_id=task.id,
            session_id=task.session_id,
            tenant_id=task.tenant_id,
            permission_tags=tuple(task.permission_tags),
            requested_by=task.requested_by,
            user_role=user_role,
            agent_name=agent_name,
        ),
        tool_name=tool_name,
        arguments=dict(arguments or {"query": "planner"}),
        confirmation_token=confirmation_token,
    )


def test_allowed_call_persists_decision_outbox_and_mcp_result() -> None:
    db = _make_test_db()
    task = _make_task(db)
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)

    observation = gateway.execute(_request(task))

    ledger = db.query(CodeAgentToolCall).one()
    outbox_events = db.query(CodeAgentAuditOutbox).all()
    outbox = next(event for event in outbox_events if event.event_type == "tool_policy.decided")
    execution_outbox = next(
        event for event in outbox_events if event.event_type == "tool_execution.completed"
    )
    assert observation.status == "succeeded"
    assert observation.permission_action == "allow"
    assert fake_mcp.calls == [("search_code", {"query": "planner"})]
    assert ledger.status == "succeeded"
    assert ledger.tenant_id == "tenant-a"
    assert ledger.permission_tags == ["public"]
    assert {event.event_type for event in outbox_events} == {
        "tool_policy.decided",
        "tool_execution.completed",
    }
    assert outbox.event_type == "tool_policy.decided"
    assert outbox.payload["permission_action"] == "allow"
    assert execution_outbox.payload["status"] == "succeeded"


def test_unavailable_policy_returns_safe_denial_without_executing_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _make_test_db()
    task = _make_task(db)
    fake_mcp = FakeMCP()
    monkeypatch.setattr(
        "app.services.codeagent_tool_gateway.load_rbac_policy",
        lambda: (_ for _ in ()).throw(
            PolicyUnavailableError("rbac", Path("private-policy.json"), "missing")
        ),
    )

    observation = ToolPolicyGateway(db=db, mcp_call=fake_mcp).execute(_request(task))

    assert observation.status == "permission_denied"
    assert observation.error_code == "POLICY_UNAVAILABLE"
    assert observation.permission_action == "deny"
    assert "private-policy.json" not in observation.reason
    assert fake_mcp.calls == []


def test_role_agent_denial_returns_permission_denied_without_calling_mcp() -> None:
    db = _make_test_db()
    task = _make_task(db)
    task.agent_name = "sql_analyst"
    db.commit()
    db.refresh(task)
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)

    observation = gateway.execute(
        _request(task, user_role="user", agent_name="sql_analyst")
    )

    assert observation.status == "permission_denied"
    assert observation.permission_action == "deny"
    assert observation.error_code is None
    assert fake_mcp.calls == []


def test_default_gateway_refreshes_deleted_and_repaired_rbac_policy(
    bound_test_runtime,
    tmp_path: Path,
) -> None:
    source_policy = Path(__file__).resolve().parents[1] / "config" / "rbac_policy.json"
    policy_path = tmp_path / "rbac-policy.json"
    policy_text = source_policy.read_text(encoding="utf-8")
    policy_path.write_text(policy_text, encoding="utf-8")
    settings = bound_test_runtime.settings.model_copy(
        update={"rbac_policy_path": str(policy_path)}
    )
    runtime = replace(bound_test_runtime, settings=settings)
    db = _make_test_db()
    task = _make_task(db)
    fake_mcp = FakeMCP()
    clear_rbac_policy_cache()

    with bind_runtime(runtime):
        gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)
        first = gateway.execute(_request(task, tool_call_id="call-allow"))
        policy_path.unlink()
        denied = gateway.execute(
            _request(
                task,
                tool_name="api_doc_search",
                tool_call_id="call-denied",
            )
        )
        policy_path.write_text(policy_text, encoding="utf-8")
        recovered = gateway.execute(
            _request(
                task,
                tool_name="code_symbol_search",
                tool_call_id="call-recovered",
            )
        )

    assert first.status == "succeeded"
    assert denied.status == "permission_denied"
    assert denied.error_code == "POLICY_UNAVAILABLE"
    assert recovered.status == "succeeded"
    assert [tool_name for tool_name, _arguments in fake_mcp.calls] == [
        "search_code",
        "code_symbol_search",
    ]


def test_default_gateway_does_not_reuse_decision_cache_after_policy_version_changes(
    bound_test_runtime,
    tmp_path: Path,
) -> None:
    source_policy = Path(__file__).resolve().parents[1] / "config" / "rbac_policy.json"
    payload = json.loads(source_policy.read_text(encoding="utf-8"))
    policy_path = tmp_path / "rbac-policy.json"
    policy_path.write_text(json.dumps(payload), encoding="utf-8")
    settings = bound_test_runtime.settings.model_copy(
        update={"rbac_policy_path": str(policy_path)}
    )
    runtime = replace(bound_test_runtime, settings=settings)
    db = _make_test_db()
    task = _make_task(db)
    request = _request(task)
    clear_rbac_policy_cache()

    with bind_runtime(runtime):
        gateway = ToolPolicyGateway(db=db, mcp_call=FakeMCP())
        allowed = gateway.decide(request)
        payload["roles"]["developer"]["tools"]["search_code"] = "deny"
        policy_path.write_text(json.dumps(payload), encoding="utf-8")
        revoked = gateway.decide(request)

    assert allowed.permission_action == "allow"
    assert revoked.permission_action == "deny"
    assert revoked.policy_version != allowed.policy_version


def test_default_gateway_blocks_when_opencode_dependency_revokes_rbac_agent(
    bound_test_runtime,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    opencode_path = tmp_path / "opencode.json"
    opencode_text = (root / "opencode.json").read_text(encoding="utf-8")
    opencode_path.write_text(opencode_text, encoding="utf-8")
    rbac_path = tmp_path / "rbac.json"
    rbac_path.write_text(
        (root / "config" / "rbac_policy.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(opencode_agent_config_module, "DEFAULT_CONFIG_PATH", opencode_path)
    settings = bound_test_runtime.settings.model_copy(
        update={"rbac_policy_path": str(rbac_path)}
    )
    runtime = replace(bound_test_runtime, settings=settings)
    db = _make_test_db()
    task = _make_task(db)
    task.agent_name = "debugger"
    db.commit()
    db.refresh(task)
    fake_mcp = FakeMCP()
    clear_opencode_project_config_cache()
    clear_rbac_policy_cache()

    with bind_runtime(runtime):
        gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)
        first = gateway.execute(
            _request(task, agent_name="debugger", tool_call_id="dependency-allow")
        )
        opencode_payload = json.loads(opencode_text)
        del opencode_payload["agents"]["debugger"]
        opencode_path.write_text(json.dumps(opencode_payload), encoding="utf-8")
        denied = gateway.execute(
            _request(
                task,
                agent_name="debugger",
                tool_name="api_doc_search",
                tool_call_id="dependency-denied",
            )
        )
        opencode_path.write_text(opencode_text, encoding="utf-8")
        recovered = gateway.execute(
            _request(
                task,
                agent_name="debugger",
                tool_name="code_symbol_search",
                tool_call_id="dependency-recovered",
            )
        )

    assert first.status == "succeeded"
    assert denied.status == "permission_denied"
    assert denied.error_code == "POLICY_UNAVAILABLE"
    assert recovered.status == "succeeded"
    assert [tool_name for tool_name, _arguments in fake_mcp.calls] == [
        "search_code",
        "code_symbol_search",
    ]


def test_default_gateway_blocks_non_utf8_opencode_dependency_without_leaking(
    bound_test_runtime,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    opencode_path = tmp_path / "private-opencode.json"
    opencode_path.write_bytes((root / "opencode.json").read_bytes())
    rbac_path = tmp_path / "private-rbac.json"
    rbac_path.write_bytes((root / "config" / "rbac_policy.json").read_bytes())
    monkeypatch.setattr(opencode_agent_config_module, "DEFAULT_CONFIG_PATH", opencode_path)
    settings = bound_test_runtime.settings.model_copy(
        update={"rbac_policy_path": str(rbac_path)}
    )
    runtime = replace(bound_test_runtime, settings=settings)
    db = _make_test_db()
    task = _make_task(db)
    fake_mcp = FakeMCP()
    clear_opencode_project_config_cache()
    clear_rbac_policy_cache()

    with bind_runtime(runtime):
        gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)
        allowed = gateway.execute(
            _request(task, tool_call_id="non-utf8-dependency-allow")
        )
        opencode_path.write_bytes(b"\xffprivate-opencode-content")
        denied = gateway.execute(
            _request(
                task,
                tool_name="api_doc_search",
                tool_call_id="non-utf8-dependency-denied",
            )
        )

    assert allowed.status == "succeeded"
    assert denied.status == "permission_denied"
    assert denied.error_code == "POLICY_UNAVAILABLE"
    assert str(tmp_path) not in denied.reason
    assert "private-opencode-content" not in denied.reason
    assert policy_readiness_snapshot()["policies"]["rbac"]["status"] == "unavailable"
    assert fake_mcp.calls == [("search_code", {"query": "planner"})]


def test_sandbox_call_receives_binding_from_persisted_task_only() -> None:
    db = _make_test_db()
    task = _make_task(db)
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)

    observation = gateway.execute(
        _request(task, tool_name="read_file", arguments={"file_path": "app.py"})
    )

    assert observation.status == "succeeded"
    assert len(fake_mcp.calls) == 1
    tool_name, execution_arguments = fake_mcp.calls[0]
    assert tool_name == "read_file"
    internal = execution_arguments["__codeagent_execution_context"]
    assert internal == {
        "task_id": task.id,
        "parent_task_id": None,
        "sandbox_binding_id": task.sandbox_binding_id,
        "tenant_id": task.tenant_id,
    }
    ledger = db.query(CodeAgentToolCall).one()
    assert "__codeagent_execution_context" not in ledger.normalized_arguments
    outbox = db.query(CodeAgentAuditOutbox).filter_by(event_type="tool_execution.completed").one()
    assert "__codeagent_execution_context" not in str(outbox.payload)


def test_invalid_handler_arguments_remain_specific_on_ledger_replay() -> None:
    db = _make_test_db()
    task = _make_task(db)
    gateway = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool)
    request = _request(
        task,
        tool_name="view_source_code",
        arguments={
            "file_path": "app/core/config.py",
            "line_start": 2,
            "line_end": 1,
        },
    )

    first = gateway.execute(request)
    replay = gateway.execute(request)

    assert first.status == replay.status == "invalid_arguments"
    assert first.error_code == replay.error_code == "MCP_INVALID_ARGUMENTS"
    assert first.result["error_code"] == replay.result["error_code"] == "MCP_INVALID_ARGUMENTS"


def test_deepresearch_without_scopes_passes_gateway_and_reaches_handler_inference(
    monkeypatch,
) -> None:
    db = _make_test_db()
    task = _make_task(db)
    graph = RecordingGraph()
    monkeypatch.setattr(
        deepresearch_retrieval,
        "build_deepresearch_retrieval_graph",
        lambda: graph,
    )
    gateway = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool)

    observation = gateway.execute(
        _request(
            task,
            tool_name="deepresearch_retrieval",
            arguments={"user_query": "Find the AgentRuntime class implementation"},
        )
    )

    assert observation.status == "succeeded"
    assert graph.states[0]["retrieval_scopes"] == [
        "code",
        "code_symbols",
        "call_graph",
    ]


def test_gateway_redacts_and_bounds_result_before_ledger_and_audit(
    monkeypatch,
    bound_test_runtime,
) -> None:
    db = _make_test_db()
    task = _make_task(db)
    def large_sensitive_result(tool_name, arguments):
        return MCPToolResult(
            tool_name=tool_name,
            payload=dict(arguments),
            status="success",
            result={
                "status": "success",
                "summary": "large search result",
                "api_key": "never-persist-this-key",
                "items": [{"value": "x" * 2000} for _ in range(2)],
            },
        )

    runtime = replace(
        bound_test_runtime,
        settings=Settings(codeagent_mcp_max_result_bytes=512),
    )
    with bind_runtime(runtime):
        observation = ToolPolicyGateway(db=db, mcp_call=large_sensitive_result).execute(
            _request(task)
        )

    ledger = db.query(CodeAgentToolCall).one()
    execution_outbox = (
        db.query(CodeAgentAuditOutbox)
        .filter_by(event_type="tool_execution.completed")
        .one()
    )
    persisted = str({
        "observation": observation.result,
        "ledger": ledger.result_summary,
        "outbox": execution_outbox.payload,
    })
    assert "never-persist-this-key" not in persisted
    assert observation.result["result_truncated"] is True
    assert ledger.result_summary["result_truncated"] is True


def test_cached_decision_keeps_each_public_tool_call_id() -> None:
    db = _make_test_db()
    task = _make_task(db)
    gateway = ToolPolicyGateway(db=db, mcp_call=FakeMCP())

    first = gateway.decide(_request(task, tool_call_id="call-a"))
    second = gateway.decide(_request(task, tool_call_id="call-b"))

    assert first.tool_call_id == "call-a"
    assert second.tool_call_id == "call-b"


def test_denied_call_never_reaches_mcp() -> None:
    db = _make_test_db()
    task = _make_task(db, permission_tags=["public", "database:read"])
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)
    request = _request(
        task,
        tool_name="readonly_sql_query",
        arguments={"sql": "select 1", "max_rows": 10, "human_confirmed": False},
        user_role="user",
    )

    observation = gateway.execute(request)

    assert observation.status == "permission_denied"
    assert observation.permission_action == "deny"
    assert fake_mcp.calls == []
    assert db.query(CodeAgentToolCall).one().status == "denied"


def test_ask_call_waits_for_confirmation_without_reaching_mcp() -> None:
    db = _make_test_db()
    task = _make_task(db, permission_tags=["public", "runtime:read"])
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)
    request = _request(
        task,
        tool_name="log_query",
        arguments={"trace_id": "trace-1", "limit": 20},
        user_role="developer",
    )

    observation = gateway.execute(request)

    assert observation.status == "waiting_confirmation"
    assert observation.permission_action == "ask"
    assert observation.requires_human_confirm is True
    assert fake_mcp.calls == []
    assert db.query(CodeAgentToolCall).one().status == "waiting_confirmation"


def test_valid_confirmation_releases_waiting_call_once() -> None:
    db = _make_test_db()
    task = _make_task(db, permission_tags=["public", "runtime:read"])
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(
        db=db,
        mcp_call=fake_mcp,
        confirmation_validator=lambda request, ledger: request.confirmation_token == "approved-token",
    )
    request = _request(
        task,
        tool_name="log_query",
        arguments={"trace_id": "trace-1", "limit": 20},
        user_role="developer",
    )
    waiting = gateway.execute(request)

    completed = gateway.execute(replace(request, confirmation_token="approved-token"))
    repeated = gateway.execute(replace(request, confirmation_token="approved-token"))

    assert waiting.status == "waiting_confirmation"
    assert completed.status == "succeeded"
    assert repeated.status == "succeeded"
    assert fake_mcp.calls == [("log_query", {"trace_id": "trace-1", "limit": 20})]


def test_repeated_succeeded_call_returns_ledger_result_without_second_mcp_call() -> None:
    db = _make_test_db()
    task = _make_task(db)
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)
    request = _request(task)

    first = gateway.execute(request)
    second = gateway.execute(request)

    assert first.status == "succeeded"
    assert second.status == "succeeded"
    assert len(fake_mcp.calls) == 1


def test_two_gateways_competing_for_execution_call_mcp_once(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    bound_test_runtime,
) -> None:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'tool-claim.sqlite3'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    setup = factory()
    task = _make_task(setup)
    request = _request(task)
    decision = ToolPolicyGateway(db=setup, mcp_call=FakeMCP()).decide(request)
    normalized, arguments_hash = tool_gateway_module._canonical_arguments(request.arguments)
    create_or_get_tool_call(
        setup,
        ToolCallCreateRequest(
            tenant_id=task.tenant_id,
            task_id=task.id,
            session_id=task.session_id,
            tool_call_id=request.tool_call_id,
            requested_by=task.requested_by,
            agent_name=task.agent_name,
            tool_name=request.tool_name,
            permission_tags=list(task.permission_tags),
            normalized_arguments=normalized,
            policy_version=decision.policy_version,
            permission_action="allow",
        ),
        arguments_hash,
    )

    real_update = tool_call_store_module._conditional_tool_call_update
    claim_barrier = threading.Barrier(2)
    mcp_started = threading.Event()
    release_mcp = threading.Event()
    counter_lock = threading.Lock()
    executing_attempts = 0
    mcp_calls: list[str] = []

    def coordinate_claim(*args, **kwargs):
        nonlocal executing_attempts
        if kwargs.get("next_status") != "executing":
            return real_update(*args, **kwargs)
        with counter_lock:
            executing_attempts += 1
            attempt_number = executing_attempts
        claim_barrier.wait(timeout=5)
        if attempt_number == 1:
            return real_update(*args, **kwargs)
        assert mcp_started.wait(timeout=5)
        return 0

    def blocking_mcp(tool_name: str, arguments: dict[str, object]) -> MCPToolResult:
        mcp_calls.append(tool_name)
        mcp_started.set()
        assert release_mcp.wait(timeout=5)
        return MCPToolResult(
            tool_name=tool_name,
            payload=arguments,
            status="success",
            result={"status": "success", "summary": "claimed once"},
        )

    monkeypatch.setattr(
        tool_call_store_module,
        "_conditional_tool_call_update",
        coordinate_claim,
    )

    def execute() -> object:
        db = factory()
        try:
            with bind_runtime(bound_test_runtime):
                return ToolPolicyGateway(db=db, mcp_call=blocking_mcp).execute(request)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {executor.submit(execute), executor.submit(execute)}
        assert mcp_started.wait(timeout=5)
        completed, pending = wait(futures, timeout=5, return_when=FIRST_COMPLETED)
        assert len(completed) == 1
        release_mcp.set()
        observations = [future.result(timeout=5) for future in completed | pending]

    assert sorted(observation.status for observation in observations) == ["conflict", "succeeded"]
    assert mcp_calls == [request.tool_name]


def test_context_tenant_mismatch_is_rejected_before_ledger_or_mcp() -> None:
    db = _make_test_db()
    task = _make_task(db)
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)
    request = _request(task)
    mismatched_context = replace(request.context, tenant_id="tenant-b")

    observation = gateway.execute(replace(request, context=mismatched_context))

    assert observation.status == "permission_denied"
    assert observation.error_code == "CONTEXT_BOUNDARY_MISMATCH"
    assert fake_mcp.calls == []
    assert db.query(CodeAgentToolCall).count() == 0


def test_existing_call_with_stale_policy_version_is_not_reexecuted() -> None:
    db = _make_test_db()
    task = _make_task(db)
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)
    request = _request(task)
    gateway.execute(request)
    ledger = db.query(CodeAgentToolCall).one()
    ledger.policy_version = "stale-policy"
    db.commit()

    observation = gateway.execute(request)

    assert observation.status == "conflict"
    assert observation.error_code == "TOOL_CALL_CONFLICT"
    assert len(fake_mcp.calls) == 1


def test_same_call_id_cannot_be_rebound_to_another_tool() -> None:
    db = _make_test_db()
    task = _make_task(db)
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)
    request = _request(task)
    gateway.execute(request)

    observation = gateway.execute(
        replace(request, tool_name="api_doc_search")
    )

    assert observation.status == "conflict"
    assert observation.error_code == "TOOL_CALL_CONFLICT"
    assert len(fake_mcp.calls) == 1


def test_existing_waiting_call_does_not_survive_permission_downgrade() -> None:
    db = _make_test_db()
    task = _make_task(db, permission_tags=["public", "runtime:read"])
    fake_mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=fake_mcp)
    request = _request(
        task,
        tool_name="log_query",
        arguments={"trace_id": "trace-1", "limit": 20},
        user_role="developer",
    )
    waiting = gateway.execute(request)

    downgraded = gateway.execute(
        replace(request, context=replace(request.context, user_role="user"))
    )

    assert waiting.status == "waiting_confirmation"
    assert downgraded.status == "conflict"
    assert downgraded.error_code == "TOOL_CALL_CONFLICT"
    assert fake_mcp.calls == []
