from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db.models import CodeAgentAuditOutbox, CodeAgentTask, CodeAgentToolCall, ChatSession
from app.services.codeagent_mcp_tools import MCPToolResult, get_mcp_tool_definition
from app.services.codeagent_sandbox import SandboxBackend
from app.services.codeagent_sandbox_tools import SandboxToolExecutor
from app.services.codeagent_tool_gateway import (
    ToolCallContext,
    ToolCallRequest,
    ToolPolicyGateway,
)
from app.services.codeagent_workspace import WorkspaceBoundary


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class RecordingRunner:
    def __init__(self, *, stdout: str = "1 passed") -> None:
        self.stdout = stdout
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        return subprocess.CompletedProcess(argv, 0, stdout=self.stdout, stderr="")


def _executor(tmp_path: Path, *, runner: RecordingRunner | None = None):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "tests").mkdir()
    (root / "tests" / "test_sample.py").write_text(
        "def test_value():\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / ".env").write_text("MODEL_API_KEY=production-secret\n", encoding="utf-8")
    boundary = WorkspaceBoundary(root)
    active_runner = runner or RecordingRunner()
    backend = SandboxBackend(
        workspace=boundary,
        mode="docker",
        image="codeagent-sandbox:test",
        runner=active_runner,
        max_output_bytes=4096,
        memory_limit="256m",
        cpu_limit="0.5",
        pids_limit=32,
        run_as_user="65532:65532",
    )
    executor = SandboxToolExecutor(
        workspace=boundary,
        backend=backend,
        write_enabled=True,
        execution_enabled=True,
        max_file_bytes=65536,
        max_patch_bytes=65536,
        default_timeout_seconds=30,
    )
    return root, executor, active_runner


def test_apply_patch_then_test_runs_in_networkless_credential_free_container(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("MODEL_API_KEY", "must-not-enter-sandbox")
    monkeypatch.setenv("DATABASE_URL", "postgresql://production")
    root, executor, runner = _executor(tmp_path)

    patched = executor.execute(
        "apply_patch",
        {"file_path": "app.py", "old_text": "VALUE = 1", "new_text": "VALUE = 2"},
    )
    tested = executor.execute("run_test", {"test_target": "tests/test_sample.py"})

    assert patched["status"] == "success"
    assert patched["changed_files"] == ["app.py"]
    assert (root / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert tested["status"] == "success"
    docker_argv, run_kwargs = runner.calls[-1]
    assert "--network" in docker_argv and "none" in docker_argv
    assert "--read-only" in docker_argv
    assert ["--cap-drop", "ALL"] == docker_argv[
        docker_argv.index("--cap-drop") : docker_argv.index("--cap-drop") + 2
    ]
    assert "--security-opt" in docker_argv and "no-new-privileges" in docker_argv
    assert "--pids-limit" in docker_argv and "32" in docker_argv
    assert "--memory" in docker_argv and "256m" in docker_argv
    assert "--cpus" in docker_argv and "0.5" in docker_argv
    assert "--user" in docker_argv and "65532:65532" in docker_argv
    workspace_mount = docker_argv[docker_argv.index("--mount") + 1]
    assert workspace_mount.endswith(",readonly")
    assert docker_argv[-5:] == ["python", "-m", "pytest", "tests/test_sample.py", "-q"]
    assert run_kwargs["shell"] is False
    assert "must-not-enter-sandbox" not in str(run_kwargs)
    assert "postgresql://production" not in str(run_kwargs)


def test_read_file_blocks_dotenv_and_patch_cannot_escape_workspace(tmp_path: Path) -> None:
    root, executor, _ = _executor(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("do-not-change", encoding="utf-8")

    secret_read = executor.execute("read_file", {"file_path": ".env"})
    escaped_patch = executor.execute(
        "apply_patch",
        {
            "file_path": "../outside.txt",
            "old_text": "do-not-change",
            "new_text": "deleted",
        },
    )
    normal_read = executor.execute("read_file", {"file_path": "app.py"})

    assert secret_read["status"] == "blocked"
    assert secret_read["error_code"] == "sandbox_sensitive_path"
    assert "production-secret" not in str(secret_read)
    assert escaped_patch["status"] == "blocked"
    assert escaped_patch["error_code"] == "sandbox_path_blocked"
    assert outside.read_text(encoding="utf-8") == "do-not-change"
    assert normal_read["status"] == "success"
    assert normal_read["lines"][0]["text"] == "VALUE = 1"
    assert root.exists()


def test_build_profiles_keep_generated_outputs_in_container_tmpfs(tmp_path: Path) -> None:
    root, executor, runner = _executor(tmp_path)
    (root / "frontend" / "console").mkdir(parents=True)

    python_build = executor.execute("run_build", {"profile": "python_compile"})
    console_build = executor.execute("run_build", {"profile": "console"})

    assert python_build["status"] == "success"
    assert console_build["status"] == "success"
    python_argv = runner.calls[-2][0]
    console_argv = runner.calls[-1][0]
    assert "PYTHONPYCACHEPREFIX=/tmp/pycache" in python_argv
    assert python_argv[-5:] == ["python", "-m", "compileall", "app", "tests"]
    assert console_argv[-6:] == [
        "npm",
        "run",
        "build",
        "--",
        "--outDir",
        "/tmp/codeagent-console-dist",
    ]


def test_registered_coding_tools_are_closed_schema_and_write_tools_are_t3() -> None:
    expected = {
        "read_file": "T1",
        "git_diff": "T1",
        "apply_patch": "T3",
        "run_test": "T3",
        "run_build": "T3",
    }

    for tool_name, risk_tier in expected.items():
        definition = get_mcp_tool_definition(tool_name)
        assert definition is not None
        assert definition.risk_tier == risk_tier
        assert definition.input_schema["additionalProperties"] is False


def test_sandbox_block_is_persisted_in_ledger_and_audit_outbox(tmp_path: Path) -> None:
    _, executor, _ = _executor(tmp_path)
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
        topic="read workspace",
        agent_name="general",
        tenant_id="tenant-a",
        permission_tags=["public"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    def sandbox_mcp(tool_name, arguments):
        result = executor.execute(tool_name, arguments)
        return MCPToolResult(
            tool_name=tool_name,
            payload=dict(arguments),
            status=str(result["status"]),
            result=result,
        )

    observation = ToolPolicyGateway(db=db, mcp_call=sandbox_mcp).execute(
        ToolCallRequest(
            tool_call_id="call-sensitive-read",
            context=ToolCallContext(
                task_id=task.id,
                session_id=task.session_id,
                tenant_id=task.tenant_id,
                permission_tags=tuple(task.permission_tags),
                requested_by=task.requested_by,
                user_role="developer",
                agent_name="general",
            ),
            tool_name="read_file",
            arguments={"file_path": ".env"},
        )
    )

    assert observation.status == "failed"
    assert observation.result["error_code"] == "sandbox_sensitive_path"
    assert db.query(CodeAgentToolCall).one().status == "failed"
    audit = db.query(CodeAgentAuditOutbox).filter_by(event_type="tool_execution.completed").one()
    assert audit.payload["output_summary"]["error_code"] == "MCP_EXECUTION_FAILED"


def test_git_diff_uses_fixed_host_readonly_backend_for_linked_worktree(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init"], cwd=repository, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "sandbox@example.invalid"],
        cwd=repository,
        check=True,
    )
    subprocess.run(["git", "config", "user.name", "Sandbox Test"], cwd=repository, check=True)
    (repository / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repository, check=True)
    worktree = tmp_path / "task-worktree"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(worktree)],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    (worktree / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    boundary = WorkspaceBoundary(worktree)
    docker_backend = SandboxBackend(
        workspace=boundary,
        mode="docker",
        image="codeagent-sandbox:test",
        runner=RecordingRunner(),
    )
    readonly_backend = SandboxBackend(workspace=boundary, mode="local")
    executor = SandboxToolExecutor(
        workspace=boundary,
        backend=docker_backend,
        readonly_backend=readonly_backend,
        write_enabled=False,
        execution_enabled=False,
        max_file_bytes=65536,
        max_patch_bytes=65536,
        default_timeout_seconds=30,
    )

    result = executor.execute("git_diff", {"file_path": "app.py"})

    assert result["status"] == "success"
    assert "-VALUE = 1" in result["diff"]
    assert "+VALUE = 2" in result["diff"]
    assert result["sandbox_policy"]["mode"] == "local"


def test_local_backend_uses_hidden_window_on_windows(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    runner = RecordingRunner(stdout="ok")
    backend = SandboxBackend(
        workspace=WorkspaceBoundary(root),
        mode="local",
        runner=runner,
    )

    result = backend.execute([sys.executable, "-c", "print('ok')"], cwd=".", timeout=5, env={})

    assert result.returncode == 0
    assert runner.calls[0][1]["encoding"] == "utf-8"
    assert runner.calls[0][1]["errors"] == "replace"
    assert runner.calls[0][1]["stdin"] is subprocess.DEVNULL
    if sys.platform == "win32":
        assert runner.calls[0][1]["creationflags"] & subprocess.CREATE_NO_WINDOW


def test_sandbox_container_artifacts_are_fail_closed_and_non_root() -> None:
    dockerfile = (PROJECT_ROOT / "Dockerfile.sandbox").read_text(encoding="utf-8")
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    dev_compose = (PROJECT_ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8")

    assert "USER 65532:65532" in dockerfile
    assert "WORKDIR /mnt/user-data" in dockerfile
    assert "COPY . ." not in dockerfile
    assert "network_mode: none" in compose
    assert "read_only: true" in compose
    assert "cap_drop:" in compose and "- ALL" in compose
    assert "no-new-privileges:true" in compose
    assert "CODEAGENT_SANDBOX_WRITE_ENABLED: ${CODEAGENT_SANDBOX_WRITE_ENABLED:-false}" in compose
    assert "CODEAGENT_SANDBOX_EXECUTION_ENABLED: ${CODEAGENT_SANDBOX_EXECUTION_ENABLED:-false}" in compose
    assert "/var/run/docker.sock" not in compose
    assert "CODEAGENT_SANDBOX_BACKEND: local" in dev_compose
    assert "CODEAGENT_SANDBOX_WRITE_ENABLED: \"false\"" in dev_compose
    assert "CODEAGENT_SANDBOX_EXECUTION_ENABLED: \"false\"" in dev_compose
