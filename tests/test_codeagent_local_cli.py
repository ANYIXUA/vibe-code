from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.cli.codeagent import load_allowed_commands, main, resolve_workspace


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "本地 project"
    root.mkdir()
    git("init", cwd=root)
    return root.resolve()


def test_find_root_from_nested_directory(repository):
    nested = repository / "src" / "deep"
    nested.mkdir(parents=True)
    assert resolve_workspace(nested) == repository


def test_git_locator_environment_cannot_redirect_workspace(repository, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    git("init", cwd=other)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    assert resolve_workspace(repository) == repository


def test_linked_worktree(repository, tmp_path):
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "initial", cwd=repository)
    linked = tmp_path / "linked tree"
    git("worktree", "add", "-b", "cli-test", str(linked), cwd=repository)
    assert resolve_workspace(linked) == linked.resolve()


def test_invalid_and_bare_roots(tmp_path):
    with pytest.raises(ValueError):
        resolve_workspace(tmp_path / "missing")
    with pytest.raises(ValueError):
        resolve_workspace(tmp_path)
    bare = tmp_path / "bare"
    git("init", "--bare", str(bare), cwd=tmp_path)
    with pytest.raises(ValueError):
        resolve_workspace(bare)


@pytest.mark.parametrize("argv", [[], ["run"], ["run", " "], ["unknown"], ["run", "task", "--unknown"]])
def test_arguments_exit_two(argv, capsys):
    assert main(argv) == 2
    assert capsys.readouterr().out == ""


def test_help_is_success_without_services(capsys):
    assert main(["--help"]) == 0
    assert "run" in capsys.readouterr().out


def test_redirected_help_is_utf8():
    environment = {**os.environ, "PYTHONIOENCODING": "ascii"}
    result = subprocess.run([sys.executable, "-m", "app.cli.codeagent", "--help"],
                            env=environment, capture_output=True)
    assert result.returncode == 0
    assert "本地" in result.stdout.decode("utf-8")


def test_workspace_error_exit_two_without_model(tmp_path, capsys):
    assert main(["run", "edit", "--workspace", str(tmp_path)]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "Git" in captured.err


def test_allow_commands_preserves_exact_argv(tmp_path):
    path = tmp_path / "allow.json"
    commands = [["python", "-c", "print('a b; $x')"], ["pytest", "tests/含 空格.py"]]
    path.write_text(json.dumps(commands), encoding="utf-8")
    assert load_allowed_commands(path) == commands


@pytest.mark.parametrize("value", [{}, ["pytest"], [[""]], [["python", 1]], [["a\u0000b"]], [[]]])
def test_invalid_allow_file(value, tmp_path):
    path = tmp_path / "allow.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ValueError):
        load_allowed_commands(path)


def test_missing_allow_file_is_preflight_error(repository, capsys):
    assert main(["run", "task", "--workspace", str(repository), "--allow-tests", str(repository / "absent.json")]) == 2
    assert not capsys.readouterr().out


def test_missing_model_configuration_before_any_write(repository, monkeypatch, capsys):
    monkeypatch.setenv("MODEL_API_KEY", "")
    monkeypatch.setenv("QWEN_API_KEY", "")
    (repository / ".env").write_text("MODEL_API_KEY=project-must-not-configure-model\n", encoding="utf-8")
    monkeypatch.chdir(repository)
    assert main(["run", "create source.py"]) == 2
    captured = capsys.readouterr()
    assert not captured.out and "MODEL_API_KEY" in captured.err
    assert not (repository / "source.py").exists()


def test_command_reports_once_and_progress_to_stderr(repository, monkeypatch, capsys):
    from app.services import codeagent_local_model, codeagent_local_runtime
    monkeypatch.setattr(codeagent_local_model, "build_local_model", lambda *a, **k: object())

    def execute(query, root, settings, model, **kwargs):
        assert root == repository and query == "inspect"
        assert kwargs["read_only"] and kwargs["approve"] is None
        kwargs["progress"]("working")
        return codeagent_local_runtime.LocalRunResult(1, "actual final report")

    monkeypatch.setattr(codeagent_local_runtime, "run_local", execute)
    assert main(["run", "inspect", "--read-only", "--workspace", str(repository)]) == 1
    captured = capsys.readouterr()
    assert captured.out == "actual final report\n"
    assert "working" in captured.err and str(repository) in captured.err and "只读" in captured.err


def test_extract_command_needs_neither_git_nor_model(tmp_path, monkeypatch, capsys):
    import zipfile
    from app.cli import codeagent
    with zipfile.ZipFile(tmp_path / "example.zip", "w") as archive:
        archive.writestr("file.txt", "done")
    monkeypatch.setenv("MODEL_API_KEY", "")
    monkeypatch.setenv("QWEN_API_KEY", "")
    monkeypatch.setattr(codeagent, "resolve_workspace", lambda *a: pytest.fail("Git preflight accessed"))
    assert main(["extract", str(tmp_path)]) == 0
    output = capsys.readouterr()
    assert "成功：example.zip" in output.out and "正在处理" in output.err
    assert (tmp_path / "example/file.txt").read_text() == "done"


def test_extract_invalid_directory_is_preflight_error(tmp_path, capsys):
    assert main(["extract", str(tmp_path / "missing")]) == 2
    assert not capsys.readouterr().out
