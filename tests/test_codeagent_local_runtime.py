import hashlib
import sys

import pytest

from app.core.config import Settings
from app.services.codeagent_local_runtime import run_local
from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall


class Script:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.tools = []

    def chat_with_tools(self, *, messages, tools, **kwargs):
        self.tools.append({tool["name"] for tool in tools})
        step = next(self.steps)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, tuple):
            tool = ModelToolCall(f"step-{len(self.tools)}", *step)
            decision = AgentDecision("call_tool", ("TOOL_REQUIRED",), (), "inspect", tool, None)
        else:
            decision = AgentDecision("finish", ("DIRECT_ANSWER",), (), "complete", None, step)
        return ModelAgentResponse(decision, "script", {})


@pytest.fixture
def local(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("service singleton accessed")
    monkeypatch.setattr("app.services.codeagent_agent_runtime.get_runtime", forbidden)
    monkeypatch.setattr("app.core.runtime.create_engine", forbidden)
    monkeypatch.setattr("redis.connection.Connection.connect", forbidden)
    monkeypatch.setattr("app.services.codeagent_tool_gateway.call_codeagent_mcp_tool", forbidden)
    def invoke(query, *steps, **kwargs):
        return run_local(query, tmp_path, Settings(_env_file=None), Script(steps), **kwargs)
    return invoke


def test_edit_check_and_diff(local, tmp_path):
    path = tmp_path / "sample.py"
    path.write_bytes(b"old\n")
    argv = [sys.executable, "-c", "print(42)"]
    result = local("完成本地任务", ("view_source_code", {"file_path": path.name}),
        ("apply_patch", {"operation": "replace", "file_path": path.name,
         "expected_hash": hashlib.sha256(path.read_bytes()).hexdigest(), "old_text": "old", "new_text": "new"}),
        ("git_diff", {"file_path": path.name}), ("run_test", {"argv": argv}),
        "任务已结束。", allowed_commands=[argv])
    assert (result.exit_code, path.read_bytes()) == (0, b"new\n"), result.report
    assert "sample.py" in result.report and "passed" in result.report


def test_interrupt_preserves_change(local, tmp_path):
    result = local("写一个文件", ("apply_patch", {"operation": "create", "file_path": "a.py", "content": "x"}),
                   KeyboardInterrupt())
    assert (result.exit_code, (tmp_path / "a.py").read_text()) == (130, "x")
    assert "a.py" in result.report and "未运行" in result.report


def test_unexecuted_claim(local):
    result = local("运行测试", "测试全部通过。", "测试全部通过。")
    assert result.exit_code == 1 and "未运行" in result.report


def test_failed_check_report_contains_bounded_diagnostics(local):
    argv = [sys.executable, "-c", "print('assertion failed: expected 42'); raise SystemExit(1)"]
    result = local("运行测试", ("run_test", {"argv": argv}), "测试失败，未完成验证。", allowed_commands=[argv])
    assert result.exit_code == 1 and "assertion failed: expected 42" in result.report.split("\n")


def test_unread_citation(local):
    result = local("解释代码", "见 x.py:27。", "见 x.py:27。", read_only=True)
    assert result.exit_code == 1 and "见 x.py:27" not in result.report


@pytest.mark.parametrize("citation", ["`有 空格.py:1`", "`有 空格.py`:1"])
def test_citation_supports_spaces_and_unicode(local, tmp_path, citation):
    (tmp_path / "有 空格.py").write_text("value = 1\n", encoding="utf-8")
    result = local("解释代码", ("view_source_code", {"file_path": "有 空格.py"}),
                   f"值为 1，见 {citation}。", read_only=True)
    assert result.exit_code == 0, result.report


def test_edit_only_can_finish_with_tests_not_run(local, tmp_path):
    result = local("写一个文件", ("apply_patch", {"operation": "create", "file_path": "new.txt", "content": "value"}),
                   ("git_diff", {}), "改动已完成，测试未运行。")
    assert result.exit_code == 0, result.report
    assert "测试未运行" in result.report and (tmp_path / "new.txt").read_text() == "value"


def test_edit_invalidates_older_source_citation(local, tmp_path):
    source = tmp_path / "source.py"
    source.write_bytes(b"value = 1\n")
    result = local("修改 source.py", ("view_source_code", {"file_path": source.name}),
        ("apply_patch", {"operation": "replace", "file_path": source.name,
         "expected_hash": hashlib.sha256(source.read_bytes()).hexdigest(), "old_text": "1", "new_text": "2"}),
        ("git_diff", {}), "value = 1，见 source.py:1。", "value = 1，见 source.py:1。")
    assert result.exit_code == 1 and "value = 1，见" not in result.report


def test_conflict_can_reread_and_preserve_external_edit(tmp_path):
    source = tmp_path / "source.py"
    source.write_bytes(b"value = 1\n")
    old_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    external = b"# external\nvalue = 1\n"

    def patch_args(version):
        return {"operation": "replace", "file_path": source.name,
                "expected_hash": version, "old_text": "1", "new_text": "2"}

    class ConcurrentScript(Script):
        def chat_with_tools(self, **kwargs):
            if len(self.tools) == 1:
                source.write_bytes(external)
            return super().chat_with_tools(**kwargs)

    script = ConcurrentScript([
        ("view_source_code", {"file_path": source.name}), ("apply_patch", patch_args(old_hash)),
        ("view_source_code", {"file_path": source.name}),
        ("apply_patch", patch_args(hashlib.sha256(external).hexdigest())), ("git_diff", {}),
        "改动已完成，测试未运行。",
    ])
    result = run_local("修改 source.py", tmp_path, Settings(_env_file=None), script)
    assert result.exit_code == 0, result.report
    assert source.read_bytes() == b"# external\nvalue = 2\n"


def test_local_creations_are_progress_without_remote_evidence_identity(local):
    steps = [("apply_patch", {"operation": "create", "file_path": f"f{i}.txt", "content": str(i)})
             for i in range(3)]
    result = local("创建三个文件", *steps, ("git_diff", {}), "文件已就绪，测试未运行。")
    assert result.exit_code == 0, result.report

def test_old_pass_after_new_write(local, tmp_path):
    argv = [sys.executable, "-c", "print(42)"]
    result = local("运行测试", ("run_test", {"argv": argv}),
        ("apply_patch", {"operation": "create", "file_path": "after.txt", "content": "new"}),
        "测试全部通过。", "测试全部通过。", allowed_commands=[argv])
    assert result.exit_code == 1, result.report
    assert "此后文件已修改" in result.report and "after.txt" in result.report


def test_second_patch_failure_shows_only_actual_changes(local, tmp_path):
    (tmp_path / "present.txt").write_bytes(b"existing")
    def create(path):
        return "apply_patch", {"operation": "create", "file_path": path, "content": "new"}
    result = local("完成两个文件", create("first.txt"), create("present.txt"))
    assert result.exit_code == 1 and (tmp_path / "present.txt").read_bytes() == b"existing"
    assert "本轮改动 first.txt" in result.report and "apply_patch" in result.report


def test_citations_follow_projected_lines(tmp_path):
    from app.services.codeagent_local_runtime import LocalContextBuilder
    import json
    builder = LocalContextBuilder(budget_tokens=5000, max_observation_bytes=128)
    receipt = {"tool_name": "view_source_code", "status": "succeeded", "tool_call_id": "c",
               "result": {"file_path": "a.py", "lines": [{"line_number": 7, "text": "x" * 1000}]}}
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c", "type": "function",
         "function": {"name": "view_source_code", "arguments": "{}"}}]},
        {"role": "tool", "name": "view_source_code", "tool_call_id": "c", "content": json.dumps(receipt)}]
    builder.build_context({"messages": messages}, final_turn=True)
    assert not builder.visible_lines
    builder.max_observation_bytes = 4096
    builder.build_context({"messages": messages}, final_turn=True)
    assert builder.visible_lines == {"a.py": {7}}


def test_budget_stop_reason(local):
    from app.services.model_errors import ModelGatewayError
    result = local("inspect", ModelGatewayError("budget limit", code="model_task_token_budget_exceeded"))
    assert result.exit_code == 1 and "model_task_token_budget_exceeded" in result.report

@pytest.mark.parametrize("before_first_turn", [True, False])
def test_cancellation_callback(local, tmp_path, before_first_turn):
    path = tmp_path / "first.txt"
    result = local("写一个文件", ("apply_patch", {"operation": "create", "file_path": path.name, "content": "x"}),
                   cancelled=lambda: before_first_turn or path.exists())
    assert result.exit_code == 130 and "cancelled" in result.report
    assert path.exists() is not before_first_turn
    if not before_first_turn:
        assert "本轮改动 first.txt" in result.report


def test_readonly_citation_and_tool_catalog(tmp_path):
    (tmp_path / "src.py").write_bytes(b"one\ntwo\n")
    script = Script([("view_source_code", {"file_path": "src.py", "line_start": 2, "line_end": 2}),
                     "见 src.py:2。"])
    result = run_local("解释第二行", tmp_path, Settings(_env_file=None), script, read_only=True)
    assert result.exit_code == 0 and "src.py:2" in result.report, result.report
    assert script.tools[0] == {"view_source_code", "list_repository_files", "grep_search_pattern", "git_diff"}


def test_identical_check_can_run_again_after_an_edit(local):
    argv = [sys.executable, "-c", "print(42)"]
    result = local("运行测试", ("run_test", {"argv": argv}),
        ("apply_patch", {"operation": "create", "file_path": "new.txt", "content": "one"}),
        ("run_test", {"argv": argv}), ("git_diff", {}), "任务已结束。", allowed_commands=[argv])
    assert result.exit_code == 0 and result.report.count("passed") == 2, result.report
