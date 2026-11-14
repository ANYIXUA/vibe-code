from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

import pytest

from app.services import codeagent_sandbox_providers as providers
from app.services.codeagent_sandbox import (
    SandboxAcquireSpec,
    SandboxCommand,
    SandboxDeadlineExhausted,
    SandboxExecutionContext,
)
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
        self.exec_timeout = False
        self.start_failure = False
        self.inspect_data: dict[str, object] | None = None
        self.current_image_id = "sha256:image-v1"
        self.image_environment: list[str] = []

    def __call__(self, argv, **kwargs):
        command = list(argv)
        self.calls.append((command, dict(kwargs)))
        action = command[1]
        if action == "image":
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(
                    [
                        {
                            "Id": self.current_image_id,
                            "Config": {"Env": self.image_environment},
                        }
                    ]
                ),
                stderr="",
            )
        if action == "inspect":
            if not self.exists:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="missing")
            assert self.inspect_data is not None
            payload = json.loads(json.dumps(self.inspect_data))
            payload["State"]["Running"] = self.running
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps([payload]),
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
            mounts = []
            for index, value in enumerate(command):
                if value != "--mount":
                    continue
                fields = command[index + 1].split(",")
                parsed = {
                    key: field_value
                    for field in fields
                    if "=" in field
                    for key, field_value in [field.split("=", 1)]
                }
                mounts.append(
                    {
                        "Type": "bind",
                        "Source": parsed["src"],
                        "Destination": parsed["dst"],
                        "RW": "readonly" not in fields,
                    }
                )
            memory_value = command[command.index("--memory") + 1]
            memory_bytes = int(memory_value[:-1]) * 1024 * 1024
            image = command[command.index("sh") - 1]
            self.inspect_data = {
                "Image": self.current_image_id,
                "Config": {
                    "Image": image,
                    "User": command[command.index("--user") + 1],
                    "WorkingDir": command[command.index("--workdir") + 1],
                    "Labels": {
                        "codeagent.sandbox.binding": self.binding,
                        "codeagent.sandbox.spec": self.spec_hash,
                    },
                    "Env": [
                        "HOME=/tmp",
                        "CI=1",
                        "CODEAGENT_GOLDEN_OFFLINE=1",
                        "PYTHONPYCACHEPREFIX=/tmp/pycache",
                    ],
                },
                "State": {"Running": False},
                "HostConfig": {
                    "NetworkMode": command[command.index("--network") + 1],
                    "ReadonlyRootfs": "--read-only" in command,
                    "CapDrop": [command[command.index("--cap-drop") + 1]],
                    "CapAdd": None,
                    "SecurityOpt": [command[command.index("--security-opt") + 1]],
                    "PidsLimit": int(command[command.index("--pids-limit") + 1]),
                    "Memory": memory_bytes,
                    "NanoCpus": int(float(command[command.index("--cpus") + 1]) * 1_000_000_000),
                    "Privileged": False,
                    "Devices": [],
                    "DeviceRequests": [],
                    "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"},
                },
                "Mounts": mounts,
            }
            return subprocess.CompletedProcess(command, 0, stdout="container-id\n", stderr="")
        if action == "start":
            if self.start_failure:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="start failed")
            self.running = True
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if action == "stop":
            self.running = False
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if action == "exec":
            if self.exec_timeout:
                raise subprocess.TimeoutExpired(command, timeout=0.1)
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


def test_docker_provider_rejects_reused_container_with_weaker_runtime_policy(
    tmp_path: Path,
) -> None:
    runner = RecordingDockerRunner()
    provider = providers.DockerSandboxProvider(runner=runner, max_output_bytes=4096)
    spec = _spec(tmp_path)
    provider.acquire(spec)
    assert runner.inspect_data is not None
    runner.inspect_data["HostConfig"]["NetworkMode"] = "bridge"

    with pytest.raises(providers.SandboxTransportError, match="runtime policy"):
        provider.acquire(spec)


@pytest.mark.parametrize("tamper", ["extra_mount", "cap_add", "secret_env", "image_id"])
def test_docker_provider_rejects_unapproved_reuse_surface(
    tmp_path: Path,
    tamper: str,
) -> None:
    runner = RecordingDockerRunner()
    provider = providers.DockerSandboxProvider(runner=runner, max_output_bytes=4096)
    spec = _spec(tmp_path)
    provider.acquire(spec)
    assert runner.inspect_data is not None
    if tamper == "extra_mount":
        runner.inspect_data["Mounts"].append(
            {
                "Type": "bind",
                "Source": str(tmp_path / "host-secrets"),
                "Destination": "/host-secrets",
                "RW": False,
            }
        )
    elif tamper == "cap_add":
        runner.inspect_data["HostConfig"]["CapAdd"] = ["SYS_ADMIN"]
    elif tamper == "secret_env":
        runner.inspect_data["Config"]["Env"].append("API_KEY=secret")
    else:
        runner.current_image_id = "sha256:image-v2"

    with pytest.raises(providers.SandboxTransportError, match="runtime policy"):
        provider.acquire(spec)


@pytest.mark.parametrize("device_field", ["Devices", "DeviceRequests", "DeviceCgroupRules"])
def test_docker_provider_rejects_each_device_passthrough_surface(
    tmp_path: Path,
    device_field: str,
) -> None:
    runner = RecordingDockerRunner()
    provider = providers.DockerSandboxProvider(runner=runner, max_output_bytes=4096)
    spec = _spec(tmp_path)
    provider.acquire(spec)
    assert runner.inspect_data is not None
    runner.inspect_data["HostConfig"][device_field] = ["unapproved-device"]

    with pytest.raises(providers.SandboxTransportError, match="runtime policy"):
        provider.acquire(spec)


def test_docker_mount_source_is_case_sensitive_for_posix_paths() -> None:
    assert providers.DockerSandboxProvider._mount_source_matches(
        "/srv/Data",
        Path("/srv/Data"),
    )
    assert not providers.DockerSandboxProvider._mount_source_matches(
        "/srv/data",
        Path("/srv/Data"),
    )


def test_docker_mount_source_accepts_case_insensitive_windows_desktop_variant() -> None:
    assert providers.DockerSandboxProvider._mount_source_matches(
        "/HOST_MNT/d/Agent/Workspace",
        Path("D:/agent/workspace"),
    )


def test_file_cleanup_uses_reserved_deadline_window() -> None:
    deadline = time.monotonic() + 10

    with pytest.raises(SandboxDeadlineExhausted, match="cleanup budget"):
        providers.DockerSandboxProvider._file_operation_timeout(deadline, 30)

    cleanup_timeout = providers.DockerSandboxProvider._file_cleanup_timeout(deadline, 15)
    assert 0 < cleanup_timeout <= 10


def test_docker_provider_rejects_sensitive_environment_baked_into_image(
    tmp_path: Path,
) -> None:
    runner = RecordingDockerRunner()
    runner.image_environment = ["API_KEY=secret"]
    provider = providers.DockerSandboxProvider(runner=runner, max_output_bytes=4096)

    with pytest.raises(providers.SandboxTransportError, match="image environment"):
        provider.acquire(_spec(tmp_path))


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


def test_docker_timeout_cleanup_failure_invalidates_session(tmp_path: Path) -> None:
    runner = RecordingDockerRunner()
    provider = providers.DockerSandboxProvider(runner=runner, max_output_bytes=4096)
    session = provider.acquire(_spec(tmp_path))
    runner.exec_timeout = True
    runner.start_failure = True

    with pytest.raises(providers.SandboxTransportError, match="restart"):
        provider.execute(
            session,
            SandboxCommand(
                argv=("python", "-c", "import time; time.sleep(30)"),
                cwd=PurePosixPath("/mnt/user-data"),
                timeout=0.1,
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


def test_local_provider_caps_process_output_before_it_can_exhaust_worker_memory(
    tmp_path: Path,
) -> None:
    spec = _spec(tmp_path)
    provider = providers.LocalSandboxProvider(max_output_bytes=512)
    session = provider.acquire(spec)

    result = provider.execute(
        session,
        SandboxCommand(
            argv=(
                sys.executable,
                "-c",
                "import sys,time;sys.stdout.write('x'*2000000);sys.stdout.flush();time.sleep(10)",
            ),
            cwd=PurePosixPath("/mnt/user-data"),
            timeout=5,
            env={},
        ),
    )

    assert result.returncode == 125
    assert result.output_limit_exceeded is True
    assert result.output_truncated is True
    assert len((result.stdout + result.stderr).encode("utf-8")) <= 512
    assert result.original_output_bytes > 512


def test_local_provider_detects_fast_output_limit_even_when_process_already_exited(
    tmp_path: Path,
) -> None:
    spec = _spec(tmp_path)
    provider = providers.LocalSandboxProvider(max_output_bytes=512)
    session = provider.acquire(spec)

    result = provider.execute(
        session,
        SandboxCommand(
            argv=(sys.executable, "-c", "import sys;sys.stdout.write('x'*2000000)"),
            cwd=PurePosixPath("/mnt/user-data"),
            timeout=5,
            env={},
        ),
    )

    assert result.returncode == 125
    assert result.output_limit_exceeded is True
    assert result.output_truncated is True
    assert result.original_output_bytes >= 1_000_000


def test_streaming_capture_keeps_command_head_tail_and_full_digest(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    provider = providers.LocalSandboxProvider(max_output_bytes=512)
    session = provider.acquire(spec)
    payload = "HEAD-" + "x" * 100_000 + "-TAIL"

    result = provider.execute(
        session,
        SandboxCommand(
            argv=(
                sys.executable,
                "-c",
                "import sys;sys.stdout.write('HEAD-'+'x'*100000+'-TAIL')",
            ),
            cwd=PurePosixPath("/mnt/user-data"),
            timeout=5,
            env={},
        ),
    )

    assert result.output_limit_exceeded is False
    assert result.output_truncated is True
    assert result.truncation_mode == "middle"
    assert result.stdout.startswith("HEAD-")
    assert result.stdout.endswith("-TAIL")
    assert result.output_sha256 == hashlib.sha256((payload + "\n").encode()).hexdigest()
    assert result.captured_output == (payload, "")
    assert "captured_output" not in result.to_dict()


def test_streaming_capture_keeps_exact_digest_when_both_channels_are_large(
    tmp_path: Path,
) -> None:
    spec = _spec(tmp_path)
    provider = providers.LocalSandboxProvider(max_output_bytes=512)
    session = provider.acquire(spec)
    stdout_payload = "OUT-" + "x" * 100_000
    stderr_payload = "ERR-" + "y" * 100_000

    result = provider.execute(
        session,
        SandboxCommand(
            argv=(
                sys.executable,
                "-c",
                (
                    "import sys;"
                    "sys.stdout.write('OUT-'+'x'*100000);"
                    "sys.stderr.write('ERR-'+'y'*100000)"
                ),
            ),
            cwd=PurePosixPath("/mnt/user-data"),
            timeout=5,
            env={},
        ),
    )

    expected = hashlib.sha256(
        (stdout_payload + "\n" + stderr_payload).encode()
    ).hexdigest()
    assert result.output_truncated is True
    assert result.output_limit_exceeded is False
    assert result.output_sha256 == expected


def test_provider_factory_rejects_unknown_backend() -> None:
    with pytest.raises(ValueError, match="unknown sandbox provider"):
        providers.create_sandbox_provider("e2b")
