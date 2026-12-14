from contextlib import closing
from dataclasses import replace

import pytest

from app.db.models import CodeAgentToolCall
from app.services.codeagent_agent_runtime import AgentRuntime, _WorkspaceVersions
from app.services.codeagent_mcp_tools import CODEAGENT_EXECUTION_CONTEXT_KEY, MCPToolResult
from app.services.codeagent_sandbox import SandboxExecutionContext
from app.services.codeagent_tool_call_store import transition_tool_call
from app.services.codeagent_tool_gateway import ToolCallRequest, ToolPolicyGateway
from test_codeagent_durable_execution import ScriptedModel, durable_task
from test_codeagent_dynamic_loop import tool_call
from test_codeagent_sandbox_tools import _executor
from test_codeagent_side_effects import approve_and_execute, effect_request


READ = ("read_file", {"file_path": "a.py"})
TEST = ("run_test", {"test_target": "tests/test_app.py"})
BUILD = ("run_build", {"profile": "python_compile"})


def patch(path="a.py", old="old", new="new"):
    return "apply_patch", {"file_path": f"/mnt/user-data/{path}", "old_text": old, "new_text": new}


def run_calls(durable_task, calls, *, restart=None, patch_result=None, model_ids=None, sandbox=None,
              before_restart=None):
    db, task, request = durable_task
    task.permission_tags = ["public", "workspace:read", "workspace:write", "workspace:execute"]
    db.commit()
    request = replace(request, permission_tags=tuple(task.permission_tags))
    model_ids = model_ids or [f"id-{i}" for i in range(len(calls))]
    model = ScriptedModel([tool_call(call_id, *call) for call_id, call in zip(model_ids, calls, strict=True)])
    sends = []
    approvals = []
    entered = []

    def provider(name, arguments):
        payload = dict(arguments)
        context = payload.pop(CODEAGENT_EXECUTION_CONTEXT_KEY, None)
        sends.append((name, payload))
        if sandbox is not None:
            result = sandbox.execute(name, payload, SandboxExecutionContext(**context))
            return MCPToolResult(name, payload, result["status"], result)
        summary = f"{name} #{len(sends)}"
        result = {"summary": summary, "returncode": 0, "stdout": summary}
        if name == "read_file":
            result.update(file_path=arguments["file_path"], lines=[{"line_number": 1, "text": summary}])
        if name == "apply_patch":
            before, after = ("a", "b") if arguments["old_text"] == "old" else ("b", "a")
            result.update(changed_files=[arguments["file_path"]], before_sha256=before * 64, after_sha256=after * 64)
            for key, value in (patch_result or {}).items():
                if value is None:
                    result.pop(key)
                else:
                    result[key] = value
        return MCPToolResult(name, arguments, "success", result)

    class Gateway(ToolPolicyGateway):
        def execute(self, request):
            entered.append(request.tool_call_id)
            return super().execute(request)

    while True:
        runtime = AgentRuntime(gateway=Gateway(db=db, mcp_call=provider), model=model)
        with closing(runtime.run(request)) as events:
            for event in events:
                completed = event.event == "tool_call_completed"
                if completed and event.payload["observation"]["status"] == "waiting_confirmation":
                    continue
                if (event.event, event.payload.get("turn")) == restart:
                    restart = None
                    if before_restart:
                        before_restart(db)
                    task.execution_claim_id = "replacement-worker"
                    db.commit()
                    request = replace(request, execution_claim_id=task.execution_claim_id)
                    break
                if event.event == "human_confirm_required":
                    pending = db.query(CodeAgentToolCall).filter_by(status="waiting_confirmation").one()
                    assert pending.tool_call_id not in approvals
                    assert len(sends) == db.query(CodeAgentToolCall).count() - 1
                    approvals.append(pending.tool_call_id)
                    transition_tool_call(db, tenant_id=task.tenant_id, task_id=task.id,
                                         tool_call_id=pending.tool_call_id,
                                         expected_status="waiting_confirmation", next_status="approved")
                    task.status, task.execution_claim_id = "running", f"approved-{len(approvals)}"
                    db.commit()
                    request = replace(request, execution_claim_id=task.execution_claim_id)
                    break
                if event.event == "duplicate_tool_call_blocked" or (
                    completed and event.payload["turn"] == len(calls)
                    and event.payload["observation"]["status"] == "succeeded"
                ):
                    rows = db.query(CodeAgentToolCall).all()
                    ids = {row.tool_call_id for row in rows}
                    assert restart is None
                    assert not model.responses
                    assert all(row.status == "succeeded" for row in rows)
                    assert set(approvals) == {
                        row.tool_call_id for row in rows
                        if row.tool_name in {"apply_patch", "run_test", "run_build"}
                    }
                    assert len(ids) == len(rows) == len(sends)
                    assert sorted(entered) == sorted([*ids, *approvals])
                    return sends
            else:
                pytest.fail(f"Unexpected runtime exit: {event}")


@pytest.mark.parametrize(("check", "file_level"), [
    (READ, True),
    (("git_diff", {"file_path": "./a.py"}), True),
    (("git_diff", {}), False),
    (("git_diff", {"file_path": None}), False),
    (TEST, False),
    (BUILD, False),
])
@pytest.mark.parametrize("restart", [None, ("tool_call_completed", 4)])
def test_recheck_after_patch(durable_task, check, file_level, restart):
    calls = [check, patch(), check, patch("b.py"), check]
    expected = calls[:-1] if file_level else calls
    assert run_calls(durable_task, calls, restart=restart) == expected


def test_real_sandbox_read_observes_committed_content_after_restart(durable_task, tmp_path):
    root, _, executor, manager, _ = _executor(tmp_path)
    read = ("read_file", {"file_path": "./app.py"})
    calls = [read, patch("app.py", "VALUE = 1", "VALUE = 2"), read]
    with closing(manager):
        assert run_calls(durable_task, calls, restart=("tool_call_completed", 2), sandbox=executor) == calls
    db, _, _ = durable_task
    reads = db.query(CodeAgentToolCall).filter_by(tool_name="read_file").order_by(CodeAgentToolCall.tool_call_id)
    assert [row.result_summary["lines"][0]["text"] for row in reads] == ["VALUE = 1", "VALUE = 2"]
    assert (root / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"


@pytest.mark.parametrize("restart", [None, ("tool_call_completed", 2), ("model_decision", 3), ("tool_call_completed", 3)])
def test_only_one_recheck_per_version(durable_task, restart):
    calls = [READ, patch(), READ, READ]
    assert run_calls(durable_task, calls, restart=restart) == calls[:-1]


@pytest.mark.parametrize("result", [
    {"changed_files": []},
    {"changed_files": ["b.py"]},
    {"changed_files": ["a.py", "b.py"]},
    {"after_sha256": "a" * 64},
    {"before_sha256": "invalid"},
])
def test_ineffective_patch_keeps_previous_version(durable_task, result):
    calls = [READ, patch(), READ]
    assert run_calls(durable_task, calls, patch_result=result) == calls[:-1]


def test_resume_legacy_patch_missing_digest(durable_task):
    calls = [READ, patch(), READ]
    assert run_calls(durable_task, calls, patch_result={"after_sha256": None},
                     restart=("tool_call_completed", 2)) == calls[:-1]


def test_resume_legacy_patch_missing_receipt_key(durable_task):
    def clear_key(db):
        db.query(CodeAgentToolCall).filter_by(tool_name="apply_patch").one().side_effect_key = None

    calls = [TEST, patch(), TEST]
    assert run_calls(durable_task, calls, restart=("tool_call_completed", 2),
                     before_restart=clear_key) == calls[:-1]


def test_only_declared_arguments_participate_in_rechecks(durable_task):
    db, _, request = durable_task
    gateway = ToolPolicyGateway(db=db, mcp_call=lambda *_: pytest.fail("invalid read dispatched"))
    invalid = ToolCallRequest("invalid", AgentRuntime._tool_context(request), "read_file",
                              {"file_path": "a.py", "timestamp": 1})
    assert gateway.execute(invalid).status == "invalid_arguments"
    assert db.query(CodeAgentToolCall).count() == 0
    fingerprint = AgentRuntime._tool_fingerprint
    assert fingerprint("log_query", {"trace_id": "one"}) != fingerprint("log_query", {"trace_id": "two"})
    assert fingerprint("read_file", {"file_path": "a.py", "line_start": 1}) == fingerprint(
        "read_file", {"line_start": 1, "file_path": "a.py"})


def test_revert_and_identical_write(durable_task):
    calls = [READ, patch(), READ, patch(old="new", new="old"), READ, patch()]
    assert run_calls(durable_task, calls) == calls[:-1]


def test_reused_model_id_stays_blocked_after_patch(durable_task):
    calls = [READ, patch(), READ]
    assert run_calls(durable_task, calls, model_ids=["read", "write", "read"]) == calls[:-1]


@pytest.mark.parametrize(("check", "target", "allowed"), [
    (("git_diff", {"file_path": "src"}), "src/a.py", True),
    (("git_diff", {"file_path": "src"}), "src2/a.py", False),
    (("git_diff", {"file_path": "*.py"}), "a.py", True),
    (("read_file", {"file_path": "/mnt/skills/a.py"}), "a.py", False),
    (("error_code_query", {"error_code": "403"}), "a.py", False),
])
def test_recheck_scope(durable_task, check, target, allowed):
    calls = [check, patch(target), check]
    assert run_calls(durable_task, calls) == (calls if allowed else calls[:-1])


def test_receipt_replay_has_one_effect_across_ledger_ids(durable_task):
    db, _, _ = durable_task
    sends = []

    def provider(name, arguments):
        sends.append(name)
        return MCPToolResult(name, arguments, "success", {
            "changed_files": ["app.py"], "before_sha256": "a" * 64, "after_sha256": "b" * 64,
        })

    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    first = effect_request(db)
    versions = _WorkspaceVersions()
    for request in (first, replace(first, tool_call_id="replay")):
        observation = approve_and_execute(db, gateway, request)
        ledger = db.query(CodeAgentToolCall).filter_by(tool_call_id=request.tool_call_id).one()
        assert observation.status == "succeeded"
        versions.record_patch(db, ledger, vars(observation))
        assert versions.version("read_file", {"file_path": "app.py"}) == 1
        assert versions.version("git_diff", {}) == 1
    assert sends == ["apply_patch"]
