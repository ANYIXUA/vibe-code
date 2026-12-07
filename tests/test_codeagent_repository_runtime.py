from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.core import runtime as runtime_module
from app.services import codeagent_repository_execution as repository_execution
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_execution_store import ExecutionCheckpointError
from app.services.codeagent_mcp_tools import execute_mcp_tool
from app.services.codeagent_repository_snapshot import RepositorySnapshotError
from app.services.codeagent_tool_gateway import (
    ToolCallContext, ToolCallRequest, ToolPolicyDecision, ToolPolicyGateway,
)
from app.services.model_governance import model_call_context


def test_missing_transport_binding_never_reads_service_repository(monkeypatch):
    task = SimpleNamespace(repository_reading=True)

    @contextmanager
    def session():
        yield SimpleNamespace(get=lambda *args: task)

    monkeypatch.setattr(runtime_module, "get_runtime", lambda: SimpleNamespace(session_factory=session))
    from app.services import codeagent_mcp_tools
    monkeypatch.setitem(codeagent_mcp_tools._TOOL_HANDLERS, "view_source_code",
                        lambda *_: pytest.fail("service repository fallback"))
    with model_call_context(task_id="task", tenant_id="tenant", tool_call_id="call"):
        result = execute_mcp_tool("view_source_code", {"file_path": "README.md"})
    assert result.status == "failed"
    assert result.result["error_code"] == "repository_binding_invalid"
    assert "lines" not in result.result


def test_repository_answers_have_no_unverified_preview_or_public_draft():
    runtime = AgentRuntime.__new__(AgentRuntime)
    runtime._repository_binding = object()
    runtime.settings = SimpleNamespace(codeagent_response_guard=False)
    assert runtime._response_preview_reporter(None, 1, []) is None
    assert runtime._public_decision({
        "action": "finish", "turn": 1, "final_answer": "private source",
        "decision_summary": "private source",
    }) == {"action": "finish", "turn": 1}


def test_revoke_during_model_call_is_checked_before_completed_answer(monkeypatch):
    runtime = AgentRuntime.__new__(AgentRuntime)
    runtime._repository_binding = object()
    runtime.gateway = SimpleNamespace(db=SimpleNamespace(
        get=lambda *args, **kwargs: object(), rollback=lambda: None))

    def revoked(*args):
        raise RepositorySnapshotError("repository_permission_denied", "revoked")

    monkeypatch.setattr(repository_execution, "authorized_binding", revoked)
    with pytest.raises(ExecutionCheckpointError) as exc:
        runtime._dynamic_result(SimpleNamespace(task_id="task"), "completed", "completed", [], [],
                                final_answer="private source")
    assert exc.value.stop_reason == "repository_permission_denied"


@pytest.mark.parametrize("permission_action", ["allow", "deny"])
def test_revoked_repository_cannot_replay_successful_cached_body(monkeypatch, permission_action):
    gateway = ToolPolicyGateway.__new__(ToolPolicyGateway)
    gateway.db = SimpleNamespace(get=lambda *args, **kwargs: SimpleNamespace(repository_reading=True))
    decision = ToolPolicyDecision(
        "call", "view_source_code", True, permission_action, False, "code_docs", "T1", "test", "",
    )
    gateway.decide = lambda _: decision

    def revoked(*args):
        raise RepositorySnapshotError("repository_permission_denied", "revoked")

    monkeypatch.setattr(repository_execution, "authorized_binding", revoked)
    # A fake database without query/execute prevents any ledger/body lookup after denial.
    request = ToolCallRequest("call", ToolCallContext(
        "task", "session", "tenant", ("public",), "alice", "user", "general",
    ), "view_source_code", {"file_path": "README.md"})
    observation = gateway._execute(request)
    assert observation.status == "permission_denied"
    assert "lines" not in observation.result


@pytest.fixture
def repository_task(bound_test_runtime, monkeypatch, tmp_path):
    from app.db.base import Base
    from app.db.models import CodeAgentTask, UserAccount
    from app.api.routes import code_agent
    from app.services import codeagent_repository_snapshot as snapshots
    from app.services.codeagent_agent_runtime import AgentRunRequest

    Base.metadata.create_all(bound_test_runtime.engine)
    roots = {}
    for name in ("alpha", "beta"):
        root = tmp_path / name
        root.mkdir()
        (root / "README.md").write_text(f"{name} 第一行\n{name} 第二行\n", encoding="utf-8")
        roots[f"https://github.com/org/{name}"] = root
    remote = {"commit": "a" * 40, "revoked": False, "prepared": []}

    def access(*args, **kwargs):
        if remote["revoked"]:
            raise RepositorySnapshotError("repository_permission_denied", "revoked")

    def prepare(url, commit, tenant, user):
        access()
        remote["prepared"].append((url, commit))
        return roots[url]

    monkeypatch.setattr(snapshots, "check_repository_access", access)
    monkeypatch.setattr(snapshots, "resolve_default_commit", lambda *args: remote["commit"])
    monkeypatch.setattr(snapshots, "prepare_snapshot", prepare)
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    user = {"username": "alice", "tenant_id": "a", "role": "developer", "permission_tags": ["public"]}
    with bound_test_runtime.session_factory() as db:
        db.add(UserAccount(username="alice", tenant_id="a", role="developer",
                           permission_tags=["public"], password_hash="unused"))
        db.commit()

        def create(query):
            payload = code_agent.CodeAgentTaskRequest(query=query)
            response = code_agent.queue_codeagent_task(payload, user, db)
            task = db.get(CodeAgentTask, response["task"]["task_id"])
            if task.status == "queued":
                task.status = "running"
                task.execution_claim_id = "claim-" + task.id[:8]
                db.commit()
            return task

        task = create("我的项目仓库是 https://github.com/org/alpha，再看 README")
        request = AgentRunRequest(
            task.id, task.session_id, "a", ("public",), task.topic,
            "alice", "developer", "general", execution_claim_id=task.execution_claim_id,
        )
        yield db, task, request, create, remote


def test_gateway_mcp_reads_pinned_repository_after_default_changes(repository_task):
    from app.services.codeagent_repository_binding import get_task_repository_binding
    db, task, request, create, remote = repository_task
    gateway = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool)
    context = AgentRuntime._tool_context(request)
    first = gateway.execute(ToolCallRequest("read-1", context, "view_source_code",
                                           {"file_path": "README.md", "line_end": 1}))
    assert first.status == "succeeded", first
    assert first.result["lines"] == [{"line_number": 1, "text": "alpha 第一行"}]
    assert get_task_repository_binding(db, task_id=task.id, tenant_id="a",
                                      username="alice").resolved_commit == "a" * 40
    create("项目地址更新为 https://github.com/org/beta")
    remote["commit"] = "b" * 40
    second = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool).execute(ToolCallRequest(
        "read-2", context, "view_source_code",
        {"file_path": "README.md", "line_start": 2, "expected_content_sha256": first.result["content_sha256"]}))
    assert second.status == "succeeded", second
    assert second.result["lines"] == [{"line_number": 2, "text": "alpha 第二行"}]
    assert remote["prepared"][-1] == ("https://github.com/org/alpha", "a" * 40)
    denied = gateway.execute(ToolCallRequest("index", context, "search_code", {"query": "README"}))
    assert denied.status == "permission_denied" and denied.error_code == "REPOSITORY_TOOL_SCOPE"


def test_cached_and_archived_results_require_current_repository_access(repository_task):
    db, _, request, _, remote = repository_task
    context = AgentRuntime._tool_context(request)
    call = ToolCallRequest("read", context, "view_source_code", {"file_path": "README.md"})
    first = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool).execute(call)
    assert first.status == "succeeded"
    remote["revoked"] = True
    gateway = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool)
    for attempt in (call, ToolCallRequest("archive", context, "get_tool_result", {"tool_call_id": "read"})):
        result = gateway.execute(attempt)
        assert result.status == "permission_denied"
        assert result.error_code == "repository_permission_denied"
        assert "alpha" not in str(result.result)


def test_trusted_context_and_snapshot_cannot_be_overridden(repository_task):
    db, _, request, _, _ = repository_task
    context = AgentRuntime._tool_context(request)
    gateway = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool)
    result = gateway.execute(ToolCallRequest("forged", context, "view_source_code", {
        "file_path": "README.md", "__codeagent_execution_context": {"binding_id": "another"},
    }))
    assert result.status == "invalid_arguments"
    assert result.error_code == "INVALID_TOOL_ARGUMENTS"


def test_repository_runtime_checkpoint_revalidates_access_before_saved_output(repository_task):
    from test_codeagent_durable_execution import ScriptedModel, interrupt_at
    from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall
    db, _, request, _, remote = repository_task
    tool = ModelAgentResponse(AgentDecision(
        "call_tool", ("NEED_SOURCE",), (), "Read README",
        ModelToolCall("model-read", "view_source_code", {"file_path": "README.md"}), None,
    ), "test-model", {})
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool),
                           model=ScriptedModel([tool]))
    interrupt_at(runtime, request, "tool_call_completed")
    assert remote["prepared"]
    remote["revoked"] = True
    resumed = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool),
                           model=ScriptedModel([]))
    events = list(resumed.run(request))
    assert events[-1].event == "failed"
    assert events[-1].payload["stop_reason"] == "repository_permission_denied"
    assert "alpha 第一行" not in str([event.payload for event in events])


def test_repository_runtime_resumes_saved_read_without_rereading(repository_task):
    from test_codeagent_durable_execution import ScriptedModel, interrupt_at
    from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall
    db, _, request, create, remote = repository_task
    tool = ModelAgentResponse(AgentDecision(
        "call_tool", ("NEED_SOURCE",), (), "Read README",
        ModelToolCall("model-read", "view_source_code", {"file_path": "README.md"}), None,
    ), "test-model", {})
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool),
                           model=ScriptedModel([tool]))
    interrupt_at(runtime, request, "tool_call_completed")
    preparations = list(remote["prepared"])
    create("项目地址更新为 https://github.com/org/beta")
    remote["commit"] = "b" * 40

    class Finish:
        def chat_with_tools(self, *, messages, tools, model):
            assert "alpha 第一行" in str(messages)
            assert "beta 第一行" not in str(messages)
            assert "search_code" not in {tool["name"] for tool in tools}
            return ModelAgentResponse(AgentDecision(
                "finish", ("SOURCE_VERIFIED",), (), "Summarize README", None,
                "org/alpha 的 README.md:1-2 包含 alpha 第一行和 alpha 第二行。",
            ), "test-model", {})

    resumed = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool), model=Finish())
    result = resumed.execute(request)
    assert result.stop_reason == "completed", result
    assert remote["prepared"] == preparations


def test_worker_takeover_after_commit_pin_reuses_original_commit(repository_task, monkeypatch):
    from dataclasses import replace
    from app.services import codeagent_repository_snapshot as snapshots
    from app.services.codeagent_repository_binding import get_task_repository_binding
    from app.db.models import CodeAgentToolCall
    db, task, request, _, remote = repository_task
    prepare = snapshots.prepare_snapshot
    monkeypatch.setattr(snapshots, "prepare_snapshot", lambda *args: (_ for _ in ()).throw(KeyboardInterrupt()))
    context = AgentRuntime._tool_context(request)
    call = ToolCallRequest("interrupted", context, "view_source_code", {"file_path": "README.md"})
    with pytest.raises(KeyboardInterrupt):
        ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool).execute(call)
    db.rollback()
    assert get_task_repository_binding(db, task_id=task.id, tenant_id="a",
                                      username="alice").resolved_commit == "a" * 40
    assert db.query(CodeAgentToolCall).filter_by(task_id=task.id).one().status == "executing"
    remote["commit"] = "b" * 40
    task.execution_claim_id = "replacement-worker"
    db.commit()
    monkeypatch.setattr(snapshots, "prepare_snapshot", prepare)
    resumed_call = replace(call, context=replace(context, execution_claim_id="replacement-worker"))
    observation = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool).execute(resumed_call)
    assert observation.status == "succeeded", observation
    assert observation.result["resolved_commit"] == "a" * 40
    assert remote["prepared"][-1] == ("https://github.com/org/alpha", "a" * 40)


def test_repository_runtime_rejects_unread_project_facts(repository_task):
    from app.services.model_gateway import AgentDecision, ModelAgentResponse
    db, _, request, _, _ = repository_task

    class FabricatedAnswer:
        def chat_with_tools(self, **kwargs):
            return ModelAgentResponse(AgentDecision(
                "finish", ("DIRECT_ANSWER",), (), "Answer", None,
                "org/alpha 使用 FastAPI 提供接口。",
            ), "test-model", {})

    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool),
                           model=FabricatedAnswer())
    result = runtime.execute(request)
    assert result.stop_reason != "completed"
    assert "FastAPI" not in str(result.final_report or "")


def test_repository_budget_failure_is_a_failed_observation(repository_task, monkeypatch):
    from app.core.runtime import get_runtime
    db, _, request, _, _ = repository_task
    monkeypatch.setattr(get_runtime().settings, "codeagent_mcp_max_result_bytes", 256)
    call = ToolCallRequest("tiny-budget", AgentRuntime._tool_context(request),
                          "view_source_code", {"file_path": "README.md"})
    result = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool).execute(call)
    assert result.status == "failed"
    assert result.error_code == "repository_output_budget"
