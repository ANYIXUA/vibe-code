from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db.models import CodeAgentAuditOutbox, CodeAgentTask, CodeAgentToolCall, ChatSession
from app.services.codeagent_mcp_tools import (
    CODEAGENT_EXECUTION_CONTEXT_KEY,
    MCPToolResult,
    get_mcp_tool_definition,
)
from app.services.codeagent_sandbox import (
    SandboxAcquireSpec,
    SandboxExecutionContext,
    SandboxLeaseManager,
)
from app.services.codeagent_sandbox_providers import LocalSandboxProvider
from app.services.codeagent_sandbox_tools import SandboxToolExecutor
from app.services.codeagent_tool_gateway import (
    ToolCallContext,
    ToolCallRequest,
    ToolPolicyGateway,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class RecordingRunner:
    def __init__(self, *, stdout: str = "1 passed") -> None:
        self.stdout = stdout
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        return subprocess.CompletedProcess(argv, 0, stdout=self.stdout, stderr="")


def _context(binding: str = "binding-a") -> SandboxExecutionContext:
    return SandboxExecutionContext(
        task_id="task-a",
        parent_task_id=None,
        sandbox_binding_id=binding,
        tenant_id="tenant-a",
    )


def _executor(
    tmp_path: Path,
    *,
    runner=None,
    write_enabled: bool = True,
    execution_enabled: bool = True,
    max_file_bytes: int = 65536,
):
    root = tmp_path / "repo"
    skills = tmp_path / "skills"
    root.mkdir()
    skills.mkdir()
    (root / "tests").mkdir()
    (root / "tests" / "test_sample.py").write_text(
        "def test_value():\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / ".env").write_text("MODEL_API_KEY=production-secret\n", encoding="utf-8")
    (skills / "SKILL.md").write_text("# Approved\n", encoding="utf-8")
    active_runner = runner or RecordingRunner()
    provider = LocalSandboxProvider(runner=active_runner, max_output_bytes=4096)

    def spec_factory(context):
        return SandboxAcquireSpec(
            context=context,
            user_data_root=root,
            skills_root=skills,
        )

    manager = SandboxLeaseManager(
        provider=provider,
        spec_factory=spec_factory,
        idle_ttl_seconds=300,
        start_reaper=False,
    )
    executor = SandboxToolExecutor(
        lease_manager=manager,
        write_enabled=write_enabled,
        execution_enabled=execution_enabled,
        max_file_bytes=max_file_bytes,
        max_patch_bytes=65536,
        default_timeout_seconds=30,
    )
    return root, skills, executor, manager, active_runner


def test_apply_patch_then_test_uses_provider_lease_without_credentials(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("MODEL_API_KEY", "must-not-enter-sandbox")
    monkeypatch.setenv("DATABASE_URL", "postgresql://production")
    root, _, executor, manager, runner = _executor(tmp_path)

    patched = executor.execute(
        "apply_patch",
        {"file_path": "app.py", "old_text": "VALUE = 1", "new_text": "VALUE = 2"},
        _context(),
    )
    tested = executor.execute(
        "run_test",
        {"test_target": "tests/test_sample.py"},
        _context(),
    )

    assert patched["status"] == "success"
    assert patched["changed_files"] == ["/mnt/user-data/app.py"]
    assert (root / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert tested["status"] == "success"
    argv, run_kwargs = runner.calls[-1]
    assert argv[-4:] == ["-m", "pytest", "tests/test_sample.py", "-q"]
    assert run_kwargs["shell"] is False
    assert "must-not-enter-sandbox" not in str(run_kwargs)
    assert "postgresql://production" not in str(run_kwargs)
    manager.close()


def test_read_file_blocks_sensitive_path_and_normalizes_virtual_path(tmp_path: Path) -> None:
    _, _, executor, manager, _ = _executor(tmp_path)

    secret = executor.execute("read_file", {"file_path": ".env"}, _context())
    normal = executor.execute("read_file", {"file_path": "app.py"}, _context())

    assert secret["status"] == "blocked"
    assert secret["error_code"] == "sandbox_sensitive_path"
    assert "production-secret" not in str(secret)
    assert normal["status"] == "success"
    assert normal["file_path"] == "/mnt/user-data/app.py"
    assert normal["lines"][0]["text"] == "VALUE = 1"
    manager.close()


def test_read_file_uses_head_truncation_with_continuation(tmp_path: Path) -> None:
    root, _, executor, manager, _ = _executor(tmp_path, max_file_bytes=120)
    content = "".join(f"line-{number:03d}\n" for number in range(1, 101))
    (root / "large.txt").write_text(content, encoding="utf-8")

    result = executor.execute("read_file", {"file_path": "large.txt"}, _context())

    assert result["status"] == "success"
    assert result["lines"][0]["text"] == "line-001"
    assert result["content_truncated"] is True
    assert result["truncation_mode"] == "head"
    assert result["next_line_start"] == result["line_end"] + 1
    assert result["original_file_bytes"] == (root / "large.txt").stat().st_size
    manager.close()


def test_read_file_can_continue_beyond_provider_byte_head(tmp_path: Path) -> None:
    root, _, executor, manager, _ = _executor(tmp_path, max_file_bytes=120)
    content = "".join(f"line-{number:03d}-{'x' * 90}\n" for number in range(1, 8))
    (root / "large.txt").write_text(content, encoding="utf-8")

    later = executor.execute(
        "read_file",
        {"file_path": "large.txt", "line_start": 4, "line_end": 4},
        _context(),
    )

    assert later["status"] == "success"
    assert later["lines"] == [
        {"line_number": 4, "text": f"line-004-{'x' * 90}"},
    ]
    assert later["next_line_start"] == 5
    manager.close()


def test_read_file_oversized_line_advances_without_pagination_loop(tmp_path: Path) -> None:
    root, _, executor, manager, _ = _executor(tmp_path, max_file_bytes=120)
    (root / "long-line.txt").write_text("x" * 1000 + "\nafter\n", encoding="utf-8")

    first = executor.execute(
        "read_file",
        {"file_path": "long-line.txt", "line_start": 1, "line_end": 1},
        _context(),
    )
    second = executor.execute(
        "read_file",
        {"file_path": "long-line.txt", "line_start": 2, "line_end": 2},
        _context(),
    )

    assert first["status"] == "success"
    assert first["lines"][0]["text"] == "x" * 120
    assert first["next_line_start"] == 2
    assert second["lines"] == [{"line_number": 2, "text": "after"}]
    assert second["next_line_start"] is None
    manager.close()


def test_read_file_does_not_skip_line_that_does_not_fit_remaining_page_budget(
    tmp_path: Path,
) -> None:
    root, _, executor, manager, _ = _executor(tmp_path, max_file_bytes=11)
    (root / "page.txt").write_text("first\nsecond\nthird\n", encoding="utf-8")

    first = executor.execute("read_file", {"file_path": "page.txt"}, _context())
    second = executor.execute(
        "read_file",
        {"file_path": "page.txt", "line_start": first["next_line_start"], "line_end": 2},
        _context(),
    )

    assert first["lines"] == [{"line_number": 1, "text": "first"}]
    assert first["next_line_start"] == 2
    assert second["lines"][0] == {"line_number": 2, "text": "second"}
    assert len("\n".join(item["text"] for item in first["lines"]).encode("utf-8")) <= 11


def test_skills_mount_is_read_only_at_tool_boundary(tmp_path: Path) -> None:
    _, _, executor, manager, _ = _executor(tmp_path)

    read = executor.execute(
        "read_file",
        {"file_path": "/mnt/skills/SKILL.md"},
        _context(),
    )
    write = executor.execute(
        "apply_patch",
        {
            "file_path": "/mnt/skills/SKILL.md",
            "old_text": "Approved",
            "new_text": "Changed",
        },
        _context(),
    )

    assert read["status"] == "success"
    assert read["file_path"] == "/mnt/skills/SKILL.md"
    assert write["status"] == "blocked"
    assert write["error_code"] == "sandbox_path_readonly"
    manager.close()


def test_build_profiles_use_session_capabilities_and_virtual_workdirs(tmp_path: Path) -> None:
    root, _, executor, manager, runner = _executor(tmp_path)
    (root / "frontend" / "console").mkdir(parents=True)

    python_build = executor.execute("run_build", {"profile": "python_compile"}, _context())
    console_build = executor.execute("run_build", {"profile": "console"}, _context())

    assert python_build["status"] == "success"
    assert console_build["status"] == "success"
    python_argv = runner.calls[-2][0]
    console_argv = runner.calls[-1][0]
    assert python_argv[-4:] == ["-m", "compileall", "app", "tests"]
    assert console_argv[-5:] == ["run", "build", "--", "--outDir", "/tmp/codeagent-console-dist"]
    manager.close()


def test_command_timeout_uses_remaining_mcp_deadline_after_acquire(tmp_path: Path) -> None:
    _, _, executor, manager, runner = _executor(tmp_path)

    result = executor.execute(
        "git_diff",
        {},
        _context(),
        deadline_monotonic=time.monotonic() + 16.5,
    )

    assert result["status"] == "success"
    command_timeout = float(runner.calls[-1][1]["timeout"])
    assert 0 < command_timeout < 2
    manager.close()


def test_command_fails_before_acquire_when_mcp_cleanup_budget_is_exhausted(
    tmp_path: Path,
) -> None:
    _, _, executor, manager, runner = _executor(tmp_path)

    result = executor.execute(
        "git_diff",
        {},
        _context(),
        deadline_monotonic=time.monotonic() + 10,
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "sandbox_deadline_exhausted"
    assert runner.calls == []
    manager.close()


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
        assert CODEAGENT_EXECUTION_CONTEXT_KEY not in definition.input_schema["properties"]


def test_sandbox_block_is_persisted_without_internal_context_leak(
    tmp_path: Path,
    bound_test_runtime,
) -> None:
    _, _, executor, manager, _ = _executor(tmp_path)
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
        public = dict(arguments)
        raw_context = public.pop(CODEAGENT_EXECUTION_CONTEXT_KEY)
        result = executor.execute(tool_name, public, SandboxExecutionContext(**raw_context))
        return MCPToolResult(
            tool_name=tool_name,
            payload=public,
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

    assert observation.status == "blocked"
    assert observation.result["error_code"] == "sandbox_sensitive_path"
    assert db.query(CodeAgentToolCall).one().status == "failed"
    audit = db.query(CodeAgentAuditOutbox).filter_by(event_type="tool_execution.completed").one()
    assert CODEAGENT_EXECUTION_CONTEXT_KEY not in str(audit.payload)
    manager.close()


def test_git_diff_runs_inside_binding_workspace(tmp_path: Path) -> None:
    root, _, executor, manager, _ = _executor(tmp_path, runner=subprocess.run)
    subprocess.run(["git", "init", "--quiet"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "sandbox@example.invalid"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Sandbox Test"], cwd=root, check=True)
    subprocess.run(["git", "add", "app.py"], cwd=root, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "initial"], cwd=root, check=True)
    (root / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    result = executor.execute("git_diff", {"file_path": "app.py"}, _context())

    assert result["status"] == "success"
    assert "-VALUE = 1" in result["diff"]
    assert "+VALUE = 2" in result["diff"]
    assert result["sandbox_policy"]["provider"] == "local"
    manager.close()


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
