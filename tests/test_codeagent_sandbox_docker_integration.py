from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from app.services.codeagent_sandbox import (
    SandboxAcquireSpec,
    SandboxCommand,
    SandboxExecutionContext,
    SandboxLeaseManager,
)
from app.services.codeagent_sandbox_providers import DockerSandboxProvider
from app.services.codeagent_sandbox_tools import SandboxToolExecutor
from app.services.codeagent_mcp_client import _CodeAgentMCPClient
from app.services.codeagent_mcp_tools import CODEAGENT_MCP_DEADLINE_KEY
from app.services.codeagent_workspace import WorkspaceViolation


IMAGE = os.getenv("CODEAGENT_SANDBOX_INTEGRATION_IMAGE", "codeagent-sandbox:test")


def _docker(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )


def _require_docker_image() -> None:
    if shutil.which("docker") is None:
        pytest.skip("Docker CLI is unavailable")
    version = _docker("version", "--format", "{{.Server.Version}}")
    if version.returncode != 0:
        pytest.skip(f"Docker engine is unavailable: {version.stderr.strip()}")
    image = _docker("image", "inspect", IMAGE)
    if image.returncode != 0:
        pytest.skip(f"sandbox integration image is unavailable: {IMAGE}")


def test_real_docker_provider_reuses_task_tree_and_preserves_workspace(
    tmp_path: Path,
) -> None:
    _require_docker_image()
    binding = f"integration-{uuid.uuid4().hex}"
    user_data = tmp_path / "user-data"
    skills = tmp_path / "skills"
    user_data.mkdir()
    skills.mkdir()
    if os.name == "posix" and os.getuid() == 0:
        os.chown(user_data, 65532, 65532)
    (skills / "SKILL.md").write_bytes(b"# Approved\n")
    parent = SandboxExecutionContext(
        task_id="parent-task",
        parent_task_id=None,
        sandbox_binding_id=binding,
        tenant_id="tenant-a",
    )
    child = SandboxExecutionContext(
        task_id="child-task",
        parent_task_id="parent-task",
        sandbox_binding_id=binding,
        tenant_id="tenant-a",
    )
    provider = DockerSandboxProvider(
        image=IMAGE,
        max_output_bytes=8192,
        transfer_chunk_bytes=1024,
        run_as_user=(
            (
                "65532:65532"
                if os.getuid() == 0
                else f"{os.getuid()}:{os.getgid()}"
            )
            if os.name == "posix"
            else "65532:65532"
        ),
    )

    def spec_factory(context: SandboxExecutionContext) -> SandboxAcquireSpec:
        return SandboxAcquireSpec(
            context=context,
            user_data_root=user_data,
            skills_root=skills,
        )

    manager = SandboxLeaseManager(
        provider=provider,
        spec_factory=spec_factory,
        idle_ttl_seconds=1,
        start_reaper=False,
    )
    session_id = ""
    try:
        with manager.acquire(parent) as lease:
            session_id = lease.session.session_id
            lease.write_file("/mnt/user-data/shared.txt", b"shared from parent\n")
            lease.write_file(
                "/mnt/user-data/test_inside_sandbox.py",
                b"def test_shared_file():\n"
                b"    assert open('shared.txt', encoding='utf-8').read() == 'shared from parent\\n'\n",
            )
        assert provider.acquire(spec_factory(parent)).session_id == session_id

        with manager.acquire(child) as lease:
            assert lease.session.session_id == session_id
            assert lease.read_file("/mnt/user-data/shared.txt", max_bytes=1024).content == (
                b"shared from parent\n"
            )
            assert lease.read_file("/mnt/skills/SKILL.md", max_bytes=1024).content == (
                b"# Approved\n"
            )
            with pytest.raises(WorkspaceViolation, match="read only"):
                lease.write_file("/mnt/skills/SKILL.md", b"changed")
            test_result = lease.execute(
                SandboxCommand(
                    argv=("python", "-m", "pytest", "-q", "test_inside_sandbox.py"),
                    cwd=PurePosixPath("/mnt/user-data"),
                    timeout=60,
                    env={},
                )
            )
            assert test_result.succeeded, test_result.to_dict()
            timed_out = lease.execute(
                SandboxCommand(
                    argv=("python", "-c", "import time; time.sleep(30)"),
                    cwd=PurePosixPath("/mnt/user-data"),
                    timeout=0.5,
                    env={},
                )
            )
            assert timed_out.timed_out is True
            assert "time.sleep(30)" not in _docker("top", session_id, "-eo", "args").stdout

            output_limited = lease.execute(
                SandboxCommand(
                    argv=(
                        "python",
                        "-c",
                        "import sys,time;sys.stdout.write('x'*2000000);sys.stdout.flush();time.sleep(30)",
                    ),
                    cwd=PurePosixPath("/mnt/user-data"),
                    timeout=10,
                    env={},
                )
            )
            assert output_limited.output_limit_exceeded is True
            assert output_limited.returncode == 125
            assert "sys.stdout.write" not in _docker("top", session_id, "-eo", "args").stdout
            recovered = lease.execute(
                SandboxCommand(
                    argv=("python", "-c", "print('recovered')"),
                    cwd=PurePosixPath("/mnt/user-data"),
                    timeout=15,
                    env={},
                )
            )
            assert recovered.succeeded is True
            assert recovered.stdout.strip() == "recovered"
            skills_write = lease.execute(
                SandboxCommand(
                    argv=(
                        "python",
                        "-c",
                        "from pathlib import Path; Path('/mnt/skills/blocked.txt').write_text('x')",
                    ),
                    cwd=PurePosixPath("/mnt/user-data"),
                    timeout=15,
                    env={},
                )
            )
            assert skills_write.returncode != 0

        assert manager.release_idle(now=time.monotonic() + 2) == 1
        assert _docker("inspect", session_id).returncode != 0
        assert (user_data / "shared.txt").read_bytes() == b"shared from parent\n"

        with manager.acquire(child) as lease:
            assert lease.read_file("/mnt/user-data/shared.txt", max_bytes=1024).content == (
                b"shared from parent\n"
            )
            assert _docker("inspect", lease.session.session_id).returncode == 0
    finally:
        manager.close()
        if session_id:
            _docker("rm", "--force", session_id)

    assert _docker("inspect", session_id).returncode != 0


def test_real_mcp_deadline_owns_docker_timeout_and_cleanup(
    tmp_path: Path, bound_test_runtime,
) -> None:
    _require_docker_image()
    binding = f"mcp-deadline-{uuid.uuid4().hex}"
    user_data = tmp_path / "user-data"
    skills = tmp_path / "skills"
    user_data.mkdir()
    skills.mkdir()
    if os.name == "posix" and os.getuid() == 0:
        os.chown(user_data, 65532, 65532)
    (user_data / "tests").mkdir()
    (user_data / "tests" / "test_slow.py").write_text(
        "import time\n\ndef test_slow():\n    time.sleep(30)\n",
        encoding="utf-8",
    )
    context = SandboxExecutionContext(
        task_id="deadline-task",
        parent_task_id=None,
        sandbox_binding_id=binding,
        tenant_id="tenant-a",
    )
    provider = DockerSandboxProvider(
        image=IMAGE,
        max_output_bytes=8192,
        run_as_user=(
            (
                "65532:65532"
                if os.getuid() == 0
                else f"{os.getuid()}:{os.getgid()}"
            )
            if os.name == "posix"
            else "65532:65532"
        ),
    )

    def spec_factory(execution_context: SandboxExecutionContext) -> SandboxAcquireSpec:
        return SandboxAcquireSpec(
            context=execution_context,
            user_data_root=user_data,
            skills_root=skills,
        )

    manager = SandboxLeaseManager(
        provider=provider,
        spec_factory=spec_factory,
        idle_ttl_seconds=60,
        start_reaper=False,
    )
    executor = SandboxToolExecutor(
        lease_manager=manager,
        write_enabled=True,
        execution_enabled=True,
        max_file_bytes=65536,
        max_patch_bytes=65536,
        default_timeout_seconds=30,
    )

    class DeadlineSession:
        async def call_tool(self, tool_name, payload):
            await asyncio.sleep(1)
            call_payload = dict(payload)
            deadline = float(call_payload.pop(CODEAGENT_MCP_DEADLINE_KEY))
            result = await asyncio.to_thread(
                executor.execute,
                tool_name,
                call_payload,
                context,
                deadline_monotonic=deadline,
            )
            body = {
                "tool_name": tool_name,
                "payload": call_payload,
                "status": result["status"],
                "result": result,
            }
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(text=json.dumps(body))],
            )

    @asynccontextmanager
    async def session_factory():
        yield DeadlineSession()

    client = _CodeAgentMCPClient(
        call_timeout_seconds=20,
        startup_timeout_seconds=2,
        session_context_factory=session_factory,
    )
    session_id = ""
    try:
        result = client.call_tool("run_test", {"test_target": "tests/test_slow.py"})
        with manager.acquire(context) as lease:
            session_id = lease.session.session_id
        assert result.status == "failed"
        assert result.result["error_code"] == "sandbox_timeout"
        assert "time.sleep(30)" not in _docker("top", session_id, "-eo", "args").stdout
        assert CODEAGENT_MCP_DEADLINE_KEY not in str(result.result)
        assert client.health_snapshot()["call_timeout_count"] == 0
    finally:
        client.close()
        manager.close()
        if session_id:
            _docker("rm", "--force", session_id)
