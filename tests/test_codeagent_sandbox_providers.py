from __future__ import annotations

import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from app.services import codeagent_sandbox_providers as providers
from app.services.codeagent_sandbox import SandboxAcquireSpec, SandboxCommand, SandboxExecutionContext
from app.services.codeagent_sandbox_paths import SandboxMountTable


def _spec(tmp_path: Path, binding: str = "binding-a") -> SandboxAcquireSpec:
    user_data = tmp_path / binding / "user-data"
    skills = tmp_path / binding / "skills"
    user_data.mkdir(parents=True)
    skills.mkdir()
    return SandboxAcquireSpec(
        context=SandboxExecutionContext(
            task_id="task-a",
            parent_task_id=None,
            sandbox_binding_id=binding,
            tenant_id="tenant-a",
        ),
        user_data_root=user_data,
        skills_root=skills,
    )


class RecordingDockerRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, object]]] = []
        self.exists = False
        self.running = False
        self.binding = ""
        self.spec_hash = ""
        self.exec_returncode = 0
        self.exec_transport_error = False

    def __call__(self, argv, **kwargs):
        command = list(argv)
        self.calls.append((command, dict(kwargs)))
        action = command[1]
        if action == "inspect":
            if not self.exists:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="missing")
            state = "true" if self.running else "false"
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=f"{self.binding}|{self.spec_hash}|{state}\n",
                stderr="",
            )
        if action == "create":
            self.exists = True
            binding_label = next(
                value for value in command if value.startswith("codeagent.sandbox.binding=")
            )
            spec_label = next(
                value for value in command if value.startswith("codeagent.sandbox.spec=")
            )
            self.binding = binding_label.split("=", 1)[1]
            self.spec_hash = spec_label.split("=", 1)[1]
            return subprocess.CompletedProcess(command, 0, stdout="container-id\n", stderr="")
        if action == "start":
            self.running = True
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if action == "exec":
            if self.exec_transport_error:
                return subprocess.CompletedProcess(
                    command,
                    1,
                    stdout="",
                    stderr="Error response from daemon: Container is not running\n",
                )
            return subprocess.CompletedProcess(
                command,
                self.exec_returncode,
                stdout="command ok\n" if self.exec_returncode == 0 else "",
                stderr="command failed\n" if self.exec_returncode else "",
            )
        if action == "rm":
            self.exists = False
            self.running = False
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected docker action: {action}")


def test_docker_provider_acquire_is_reusable_and_keeps_security_mounts(tmp_path: Path) -> None:
    runner = RecordingDockerRunner()
    provider = providers.DockerSandboxProvider(
        image="codeagent-sandbox:test",
        container_runtime="docker",
        runner=runner,
        max_output_bytes=4096,
        memory_limit="256m",
        cpu_limit="0.5",
        pids_limit=32,
        run_as_user="65532:65532",
        transfer_chunk_bytes=1024,
    )
    spec = _spec(tmp_path)

    first = provider.acquire(spec)
    second = provider.acquire(spec)

    assert first.session_id == second.session_id
    create_calls = [argv for argv, _ in runner.calls if argv[1] == "create"]
    assert len(create_calls) == 1
    create = create_calls[0]
    assert ["--network", "none"] == create[create.index("--network") : create.index("--network") + 2]
    assert "--read-only" in create
    assert ["--cap-drop", "ALL"] == create[create.index("--cap-drop") : create.index("--cap-drop") + 2]
    assert "no-new-privileges" in create
    assert "32" in create and "256m" in create and "0.5" in create
    mounts = [create[index + 1] for index, value in enumerate(create) if value == "--mount"]
    assert any("dst=/mnt/user-data" in mount and "readonly" not in mount for mount in mounts)
    assert any("dst=/mnt/skills" in mount and mount.endswith(",readonly") for mount in mounts)


def test_docker_provider_executes_in_existing_session_and_releases(tmp_path: Path) -> None:
    runner = RecordingDockerRunner()
    provider = providers.DockerSandboxProvider(runner=runner, max_output_bytes=4096)
    session = provider.acquire(_spec(tmp_path))

    result = provider.execute(
        session,
        SandboxCommand(
            argv=("python", "--version"),
            cwd=PurePosixPath("/mnt/user-data"),
            timeout=5,
            env={"CI": "1"},
        ),
    )
    provider.release(session)

    assert result.succeeded is True
    exec_call = next(argv for argv, _ in runner.calls if argv[1] == "exec")
    assert "--workdir" in exec_call and "/mnt/user-data" in exec_call
    assert exec_call[-2:] == ["python", "--version"]
    assert runner.exists is False


def test_docker_provider_returns_command_failure_without_transport_exception(
    tmp_path: Path,
) -> None:
    runner = RecordingDockerRunner()
    runner.exec_returncode = 7
    provider = providers.DockerSandboxProvider(runner=runner, max_output_bytes=4096)
    session = provider.acquire(_spec(tmp_path))

    result = provider.execute(
        session,
        SandboxCommand(
            argv=("python", "-c", "raise SystemExit(7)"),
            cwd=PurePosixPath("/mnt/user-data"),
            timeout=5,
            env={},
        ),
    )

    assert result.returncode == 7
    assert result.stderr == "command failed\n"


def test_docker_provider_classifies_daemon_exec_failure_as_transport_error(
    tmp_path: Path,
) -> None:
    runner = RecordingDockerRunner()
    runner.exec_transport_error = True
    provider = providers.DockerSandboxProvider(runner=runner, max_output_bytes=4096)
    session = provider.acquire(_spec(tmp_path))

    with pytest.raises(providers.SandboxTransportError, match="not running"):
        provider.execute(
            session,
            SandboxCommand(
                argv=("python", "--version"),
                cwd=PurePosixPath("/mnt/user-data"),
                timeout=5,
                env={},
            ),
        )


def test_local_provider_reads_writes_and_executes_through_virtual_mounts(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    (spec.user_data_root / "value.txt").write_text("before", encoding="utf-8")
    table = SandboxMountTable(
        user_data_root=spec.user_data_root,
        skills_root=spec.skills_root,
    )
    provider = providers.LocalSandboxProvider(max_output_bytes=4096)
    session = provider.acquire(spec)
    target = table.resolve("/mnt/user-data/value.txt", for_write=True)

    written = provider.write_file(session, target, b"after")
    read = provider.read_file(session, target, 100)
    result = provider.execute(
        session,
        SandboxCommand(
            argv=(sys.executable, "-c", "print('ok')"),
            cwd=PurePosixPath("/mnt/user-data"),
            timeout=5,
            env={},
        ),
    )

    assert written.bytes_written == 5
    assert read.content == b"after"
    assert result.stdout.strip() == "ok"


def test_provider_factory_rejects_unknown_backend() -> None:
    with pytest.raises(ValueError, match="unknown sandbox provider"):
        providers.create_sandbox_provider("e2b")
