from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from app.services.codeagent_sandbox import (
    SAFE_EXPLICIT_ENV_KEYS,
    SAFE_PARENT_ENV_KEYS,
    SENSITIVE_ENV_PATTERN,
    SandboxAcquireSpec,
    SandboxCommand,
    SandboxFileRead,
    SandboxFileWrite,
    SandboxResult,
    SandboxSession,
    truncate_command_output,
)
from app.services.codeagent_sandbox_paths import SandboxResolvedPath, parse_numeric_sandbox_user
from app.services.codeagent_sandbox_transfer import Base64ChunkWriter, SandboxTransportError
from app.services.codeagent_workspace import WorkspaceBoundary, WorkspaceViolation


Runner = Any


@dataclass(frozen=True)
class _ProcessCapture:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    output_limit_exceeded: bool
    original_output_bytes: int


def _terminate_process_tree(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        try:
            os.killpg(process.pid, 9)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _run_bounded_process(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float,
    max_output_bytes: int,
) -> _ProcessCapture:
    """Capture a child into bounded temporary files, never unbounded RAM."""

    capture_limit = max(1_048_576, max_output_bytes * 16)
    started = time.monotonic()
    timed_out = False
    output_limit_exceeded = False
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": dict(env),
        "stdin": subprocess.DEVNULL,
        "shell": False,
        "start_new_session": sys.platform != "win32",
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        )
        popen_kwargs.pop("start_new_session", None)

    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        process = subprocess.Popen(
            list(argv),
            stdout=stdout_file,
            stderr=stderr_file,
            **popen_kwargs,
        )
        while process.poll() is None:
            captured_bytes = (
                os.fstat(stdout_file.fileno()).st_size
                + os.fstat(stderr_file.fileno()).st_size
            )
            if captured_bytes > capture_limit:
                output_limit_exceeded = True
                _terminate_process_tree(process)
                break
            if time.monotonic() - started >= timeout:
                timed_out = True
                _terminate_process_tree(process)
                break
            time.sleep(0.01)
        if process.poll() is None:
            process.wait(timeout=5)

        stdout_size = os.fstat(stdout_file.fileno()).st_size
        stderr_size = os.fstat(stderr_file.fileno()).st_size
        original_output_bytes = stdout_size + 1 + stderr_size
        stdout_file.seek(0)
        stdout_payload = stdout_file.read(capture_limit)
        remaining = max(0, capture_limit - len(stdout_payload))
        stderr_file.seek(0)
        stderr_payload = stderr_file.read(remaining)

    if timed_out:
        returncode = 124
    elif output_limit_exceeded:
        returncode = 125
    else:
        returncode = int(process.returncode or 0)
    return _ProcessCapture(
        returncode=returncode,
        stdout=stdout_payload.decode("utf-8", errors="replace"),
        stderr=stderr_payload.decode("utf-8", errors="replace"),
        timed_out=timed_out,
        output_limit_exceeded=output_limit_exceeded,
        original_output_bytes=original_output_bytes,
    )


def _validated_argv(argv: Sequence[str]) -> list[str]:
    if not argv or len(argv) > 128:
        raise ValueError("sandbox argv must contain between 1 and 128 entries")
    command: list[str] = []
    for item in argv:
        if not isinstance(item, str) or not item or "\x00" in item or len(item) > 4000:
            raise ValueError("sandbox argv contains an invalid entry")
        command.append(item)
    return command


def _sanitized_environment(explicit: Mapping[str, str]) -> dict[str, str]:
    sanitized = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in SAFE_PARENT_ENV_KEYS and not SENSITIVE_ENV_PATTERN.search(key)
    }
    for key, value in explicit.items():
        normalized = str(key).upper()
        if normalized in SAFE_EXPLICIT_ENV_KEYS and not SENSITIVE_ENV_PATTERN.search(normalized):
            sanitized[str(key)] = str(value)
    sanitized.update(
        {
            "CI": "1",
            "CODEAGENT_GOLDEN_OFFLINE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(Path(os.getenv("TEMP") or os.getenv("TMP") or ".").resolve()),
            "NO_PROXY": "*",
            "PYTHONHASHSEED": "0",
        }
    )
    return sanitized


def _runner_kwargs(*, cwd: Path, env: Mapping[str, str], timeout: float) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": dict(env),
        "capture_output": True,
        "stdin": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "check": False,
        "timeout": timeout,
        "shell": False,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


class LocalSandboxProvider:
    name = "local"

    def __init__(self, *, runner: Runner = subprocess.run, max_output_bytes: int = 65536) -> None:
        if max_output_bytes < 256:
            raise ValueError("max_output_bytes must be at least 256")
        self.runner = runner
        self.max_output_bytes = max_output_bytes

    def acquire(self, spec: SandboxAcquireSpec) -> SandboxSession:
        user_data = WorkspaceBoundary(spec.user_data_root).root
        skills = WorkspaceBoundary(spec.skills_root).root
        return SandboxSession(
            provider=self.name,
            session_id=f"local-{spec.context.sandbox_binding_id}",
            binding_id=spec.context.sandbox_binding_id,
            user_data_root=user_data,
            skills_root=skills,
            python_executable=sys.executable,
            npm_executable="npm.cmd" if sys.platform == "win32" else "npm",
        )

    def execute(self, session: SandboxSession, command: SandboxCommand) -> SandboxResult:
        argv = _validated_argv(command.argv)
        execution_cwd = self._host_cwd(session, command.cwd)
        env = _sanitized_environment(command.env)
        started_at = time.perf_counter()
        if self.runner is subprocess.run:
            captured = _run_bounded_process(
                argv,
                cwd=execution_cwd,
                env=env,
                timeout=command.timeout,
                max_output_bytes=self.max_output_bytes,
            )
            returncode = captured.returncode
            stdout = captured.stdout
            stderr = captured.stderr
            timed_out = captured.timed_out
            output_limit_exceeded = captured.output_limit_exceeded
            captured_output_bytes = captured.original_output_bytes
        else:
            try:
                completed = self.runner(
                    argv,
                    **_runner_kwargs(cwd=execution_cwd, env=env, timeout=command.timeout),
                )
                returncode = int(completed.returncode)
                stdout = str(completed.stdout or "")
                stderr = str(completed.stderr or "")
                timed_out = False
            except subprocess.TimeoutExpired as exc:
                returncode = 124
                stdout = self._decode_timeout(exc.stdout)
                stderr = self._decode_timeout(exc.stderr) or "Sandbox command timed out."
                timed_out = True
            output_limit_exceeded = False
            captured_output_bytes = len((stdout + "\n" + stderr).encode("utf-8"))
        if timed_out and not stderr:
            stderr = "Sandbox command timed out."
        if output_limit_exceeded and not stderr:
            stderr = "Sandbox command exceeded the output capture limit."
        output = truncate_command_output(stdout, stderr, max_bytes=self.max_output_bytes)
        return SandboxResult(
            returncode=returncode,
            stdout=output.stdout,
            stderr=output.stderr,
            timed_out=timed_out,
            output_truncated=output.truncated or output_limit_exceeded,
            output_sha256=output.sha256,
            duration_ms=int((time.perf_counter() - started_at) * 1000),
            sandbox_policy={
                "provider": self.name,
                "mode": self.name,
                "network": "development-host",
                "shell": False,
                "run_as_user": "current-user",
                "credentials_forwarded": False,
            },
            truncation_mode=output.mode or ("middle" if output_limit_exceeded else None),
            original_output_bytes=max(output.original_bytes, captured_output_bytes),
            output_limit_exceeded=output_limit_exceeded,
        )

    def read_file(
        self,
        session: SandboxSession,
        path: SandboxResolvedPath,
        max_bytes: int,
        *,
        line_start: int = 1,
        max_lines: int | None = None,
    ) -> SandboxFileRead:
        relative = path.mount.boundary.relative_path(path.host_path)
        if line_start == 1 and max_lines is None:
            result = path.mount.boundary.read_bytes_head(relative, max_bytes=max_bytes)
        else:
            result = path.mount.boundary.read_bytes_window(
                relative,
                line_start=line_start,
                max_lines=max_lines or 1,
                max_bytes=max_bytes,
            )
        return SandboxFileRead(
            content=result.content,
            original_bytes=result.original_bytes,
            sha256=result.sha256,
            truncated=result.truncated,
            line_start=result.line_start,
            line_end=result.line_end,
            next_line_start=result.next_line_start,
            line_truncated=result.line_truncated,
        )

    def write_file(
        self,
        session: SandboxSession,
        path: SandboxResolvedPath,
        content: bytes,
    ) -> SandboxFileWrite:
        if not path.writable:
            raise WorkspaceViolation("sandbox mount is read only")
        relative = path.mount.boundary.relative_path(path.host_path)
        result = path.mount.boundary.write_bytes_atomic(relative, bytes(content))
        return SandboxFileWrite(bytes_written=result.bytes_written, sha256=result.after_sha256)

    def release(self, session: SandboxSession) -> None:
        return None

    @staticmethod
    def _host_cwd(session: SandboxSession, cwd: PurePosixPath) -> Path:
        raw = cwd.as_posix()
        if raw == "/mnt/user-data" or raw.startswith("/mnt/user-data/"):
            root = WorkspaceBoundary(session.user_data_root)
            relative = raw.removeprefix("/mnt/user-data").lstrip("/") or "."
        elif raw == "/mnt/skills" or raw.startswith("/mnt/skills/"):
            root = WorkspaceBoundary(session.skills_root)
            relative = raw.removeprefix("/mnt/skills").lstrip("/") or "."
        else:
            raise WorkspaceViolation("sandbox cwd is outside the virtual mount table")
        resolved = root.resolve(relative, must_exist=True)
        if not resolved.is_dir():
            raise WorkspaceViolation("sandbox cwd must be a directory")
        return resolved

    @staticmethod
    def _decode_timeout(value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return str(value)


class DockerSandboxProvider:
    name = "docker"

    def __init__(
        self,
        *,
        image: str = "codeagent-sandbox:local",
        container_runtime: str = "docker",
        runner: Runner = subprocess.run,
        max_output_bytes: int = 65536,
        memory_limit: str = "512m",
        cpu_limit: str = "1.0",
        pids_limit: int = 64,
        run_as_user: str = "65532:65532",
        transfer_chunk_bytes: int = 16384,
    ) -> None:
        if max_output_bytes < 256:
            raise ValueError("max_output_bytes must be at least 256")
        if pids_limit < 1:
            raise ValueError("pids_limit must be positive")
        parse_numeric_sandbox_user(run_as_user)
        self.image = image
        self.container_runtime = container_runtime
        self.runner = runner
        self.max_output_bytes = max_output_bytes
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.pids_limit = pids_limit
        self.run_as_user = run_as_user
        self.transfer_chunk_bytes = transfer_chunk_bytes

    def acquire(self, spec: SandboxAcquireSpec) -> SandboxSession:
        binding = spec.context.sandbox_binding_id
        container_name = "codeagent-sandbox-" + hashlib.sha256(binding.encode("utf-8")).hexdigest()[:20]
        spec_hash = self._spec_hash(spec)
        inspected = self._run_docker(
            ["inspect", container_name],
            timeout=10,
            check=False,
        )
        running = False
        if inspected.returncode == 0:
            try:
                documents = json.loads(str(inspected.stdout or ""))
                document = documents[0]
            except (IndexError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise SandboxTransportError(
                    "existing sandbox container inspect response is invalid"
                ) from exc
            running = self._validate_existing_container(
                document,
                spec=spec,
                binding=binding,
                spec_hash=spec_hash,
            )
        else:
            self._create_container(spec, container_name, spec_hash)
        if not running:
            self._run_docker(["start", container_name], timeout=30)
        return SandboxSession(
            provider=self.name,
            session_id=container_name,
            binding_id=binding,
            user_data_root=Path(spec.user_data_root).resolve(),
            skills_root=Path(spec.skills_root).resolve(),
            python_executable="python",
            npm_executable="npm",
        )

    def execute(self, session: SandboxSession, command: SandboxCommand) -> SandboxResult:
        argv = _validated_argv(command.argv)
        if not self._valid_virtual_cwd(command.cwd):
            raise WorkspaceViolation("sandbox cwd is outside the virtual mount table")
        docker_argv = ["exec", "--workdir", command.cwd.as_posix()]
        for key, value in _sanitized_environment(command.env).items():
            if key in {"CI", "CODEAGENT_GOLDEN_OFFLINE", "GIT_CONFIG_NOSYSTEM", "NO_PROXY", "PYTHONHASHSEED"}:
                docker_argv.extend(["--env", f"{key}={value}"])
        docker_argv.extend([session.session_id, *argv])
        started_at = time.perf_counter()
        if self.runner is subprocess.run:
            captured = _run_bounded_process(
                [self.container_runtime, *docker_argv],
                cwd=Path.cwd(),
                env=_sanitized_environment({}),
                timeout=command.timeout,
                max_output_bytes=self.max_output_bytes,
            )
            self._raise_for_exec_transport_failure(captured)
            returncode = captured.returncode
            stdout = captured.stdout
            stderr = captured.stderr
            timed_out = captured.timed_out
            output_limit_exceeded = captured.output_limit_exceeded
            captured_output_bytes = captured.original_output_bytes
        else:
            try:
                completed = self._run_docker(
                    docker_argv,
                    timeout=command.timeout,
                    check=False,
                )
                self._raise_for_exec_transport_failure(completed)
                returncode = int(completed.returncode)
                stdout = str(completed.stdout or "")
                stderr = str(completed.stderr or "")
                timed_out = False
            except subprocess.TimeoutExpired as exc:
                returncode = 124
                stdout = LocalSandboxProvider._decode_timeout(exc.stdout)
                stderr = LocalSandboxProvider._decode_timeout(exc.stderr)
                timed_out = True
            output_limit_exceeded = False
            captured_output_bytes = len((stdout + "\n" + stderr).encode("utf-8"))
        if timed_out or output_limit_exceeded:
            self._restart_after_timeout(session.session_id)
        if timed_out and not stderr:
            stderr = "Sandbox command timed out."
        if output_limit_exceeded and not stderr:
            stderr = "Sandbox command exceeded the output capture limit."
        output = truncate_command_output(stdout, stderr, max_bytes=self.max_output_bytes)
        return SandboxResult(
            returncode=returncode,
            stdout=output.stdout,
            stderr=output.stderr,
            timed_out=timed_out,
            output_truncated=output.truncated or output_limit_exceeded,
            output_sha256=output.sha256,
            duration_ms=int((time.perf_counter() - started_at) * 1000),
            sandbox_policy={
                "provider": self.name,
                "mode": self.name,
                "network": "none",
                "shell": False,
                "run_as_user": self.run_as_user,
                "memory_limit": self.memory_limit,
                "cpu_limit": self.cpu_limit,
                "pids_limit": self.pids_limit,
                "credentials_forwarded": False,
            },
            truncation_mode=output.mode or ("middle" if output_limit_exceeded else None),
            original_output_bytes=max(output.original_bytes, captured_output_bytes),
            output_limit_exceeded=output_limit_exceeded,
        )

    def read_file(
        self,
        session: SandboxSession,
        path: SandboxResolvedPath,
        max_bytes: int,
        *,
        line_start: int = 1,
        max_lines: int | None = None,
    ) -> SandboxFileRead:
        return LocalSandboxProvider(max_output_bytes=self.max_output_bytes).read_file(
            session,
            path,
            max_bytes,
            line_start=line_start,
            max_lines=max_lines,
        )

    def write_file(
        self,
        session: SandboxSession,
        path: SandboxResolvedPath,
        content: bytes,
    ) -> SandboxFileWrite:
        writer = Base64ChunkWriter(
            lambda argv, input_text=None: self._control_exec(
                session,
                argv,
                input_text=input_text,
            ),
            chunk_bytes=self.transfer_chunk_bytes,
        )
        return writer.write(path, bytes(content))

    def release(self, session: SandboxSession) -> None:
        result = self._run_docker(["rm", "--force", session.session_id], timeout=15, check=False)
        if result.returncode != 0 and "No such container" not in str(result.stderr or ""):
            raise SandboxTransportError(str(result.stderr or "sandbox release failed").strip())

    def _create_container(
        self,
        spec: SandboxAcquireSpec,
        container_name: str,
        spec_hash: str,
    ) -> None:
        user_mount = self._mount_value(spec.user_data_root, "/mnt/user-data", readonly=False)
        skills_mount = self._mount_value(spec.skills_root, "/mnt/skills", readonly=True)
        self._run_docker(
            [
                "create",
                "--name",
                container_name,
                "--label",
                f"codeagent.sandbox.binding={spec.context.sandbox_binding_id}",
                "--label",
                f"codeagent.sandbox.spec={spec_hash}",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                str(self.pids_limit),
                "--memory",
                self.memory_limit,
                "--cpus",
                self.cpu_limit,
                "--user",
                self.run_as_user,
                "--workdir",
                "/mnt/user-data",
                "--mount",
                user_mount,
                "--mount",
                skills_mount,
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=64m",
                "--env",
                "HOME=/tmp",
                "--env",
                "CI=1",
                "--env",
                "CODEAGENT_GOLDEN_OFFLINE=1",
                "--env",
                "PYTHONPYCACHEPREFIX=/tmp/pycache",
                self.image,
                "sh",
                "-c",
                "trap 'exit 0' TERM INT; while :; do sleep 3600; done",
            ],
            timeout=30,
        )

    def _control_exec(
        self,
        session: SandboxSession,
        argv: Sequence[str],
        *,
        input_text: str | None,
    ):
        command = ["exec"]
        if input_text is not None:
            command.append("-i")
        command.extend(["--workdir", "/mnt/user-data", session.session_id, *_validated_argv(argv)])
        return self._run_docker(command, timeout=30, input_text=input_text, check=False)

    def _restart_after_timeout(self, container_name: str) -> None:
        try:
            stopped = self._run_docker(
                ["stop", "--time", "0", container_name],
                timeout=10,
                check=False,
            )
            started = self._run_docker(["start", container_name], timeout=30, check=False)
        except Exception as exc:
            raise SandboxTransportError("sandbox container restart failed") from exc
        if int(stopped.returncode) != 0 or int(started.returncode) != 0:
            message = str(started.stderr or stopped.stderr or "restart failed").strip()
            raise SandboxTransportError(f"sandbox container restart failed: {message}")

    @staticmethod
    def _raise_for_exec_transport_failure(completed) -> None:
        if int(completed.returncode) == 0:
            return
        message = str(completed.stderr or "").strip()
        folded = message.casefold()
        if folded.startswith("error response from daemon:") or any(
            marker in folded
            for marker in (
                "cannot connect to the docker daemon",
                "error during connect",
            )
        ):
            raise SandboxTransportError(message or "docker exec transport failed")

    def _run_docker(
        self,
        arguments: Sequence[str],
        *,
        timeout: float,
        input_text: str | None = None,
        check: bool = True,
    ):
        argv = [self.container_runtime, *arguments]
        kwargs = _runner_kwargs(
            cwd=Path.cwd(),
            env=_sanitized_environment({}),
            timeout=timeout,
        )
        if input_text is not None:
            kwargs["stdin"] = None
            kwargs["input"] = input_text
        completed = self.runner(argv, **kwargs)
        if check and int(completed.returncode) != 0:
            raise SandboxTransportError(
                str(completed.stderr or f"{self.container_runtime} command failed").strip()
            )
        return completed

    def _spec_hash(self, spec: SandboxAcquireSpec) -> str:
        payload = "|".join(
            [
                self.image,
                str(Path(spec.user_data_root).resolve()),
                str(Path(spec.skills_root).resolve()),
                self.run_as_user,
                self.memory_limit,
                self.cpu_limit,
                str(self.pids_limit),
                "network=none",
                "rootfs=readonly",
                "cap_drop=all",
                "no_new_privileges=true",
                "tmpfs=/tmp:rw,noexec,nosuid,size=64m",
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _validate_existing_container(
        self,
        document: object,
        *,
        spec: SandboxAcquireSpec,
        binding: str,
        spec_hash: str,
    ) -> bool:
        if not isinstance(document, dict):
            raise SandboxTransportError("existing sandbox container inspect response is invalid")
        config = document.get("Config")
        state = document.get("State")
        host = document.get("HostConfig")
        mounts = document.get("Mounts")
        if not isinstance(config, dict) or not isinstance(state, dict) or not isinstance(host, dict):
            raise SandboxTransportError("existing sandbox container inspect response is invalid")
        if not isinstance(mounts, list):
            raise SandboxTransportError("existing sandbox container inspect response is invalid")

        labels = config.get("Labels")
        expected_checks = {
            "binding label": isinstance(labels, dict)
            and labels.get("codeagent.sandbox.binding") == binding,
            "spec label": isinstance(labels, dict)
            and labels.get("codeagent.sandbox.spec") == spec_hash,
            "image": config.get("Image") == self.image,
            "user": config.get("User") == self.run_as_user,
            "workdir": config.get("WorkingDir") == "/mnt/user-data",
            "network": host.get("NetworkMode") == "none",
            "readonly rootfs": host.get("ReadonlyRootfs") is True,
            "capabilities": {str(value).casefold() for value in host.get("CapDrop") or []}
            == {"all"},
            "no-new-privileges": any(
                str(value).casefold() in {"no-new-privileges", "no-new-privileges:true"}
                for value in host.get("SecurityOpt") or []
            ),
            "privileged": host.get("Privileged") is False,
            "pids limit": int(host.get("PidsLimit") or 0) == self.pids_limit,
            "memory limit": int(host.get("Memory") or 0) == self._parse_size(self.memory_limit),
            "cpu limit": int(host.get("NanoCpus") or 0)
            == int(float(self.cpu_limit) * 1_000_000_000),
            "tmpfs": self._valid_tmpfs(host.get("Tmpfs")),
            "mounts": self._valid_mounts(mounts, spec),
        }
        mismatch = next((name for name, valid in expected_checks.items() if not valid), None)
        if mismatch is not None:
            raise SandboxTransportError(
                f"existing sandbox container runtime policy does not match: {mismatch}"
            )
        return bool(state.get("Running"))

    def _valid_mounts(self, mounts: list[object], spec: SandboxAcquireSpec) -> bool:
        expected = {
            "/mnt/user-data": (Path(spec.user_data_root).resolve(), True),
            "/mnt/skills": (Path(spec.skills_root).resolve(), False),
        }
        actual: dict[str, tuple[str, bool]] = {}
        for mount in mounts:
            if not isinstance(mount, dict) or mount.get("Type") != "bind":
                continue
            destination = str(mount.get("Destination") or "")
            if destination in expected:
                actual[destination] = (
                    str(mount.get("Source") or ""),
                    bool(mount.get("RW")),
                )
        if set(actual) != set(expected):
            return False
        return all(
            writable == actual[destination][1]
            and self._mount_source_matches(actual[destination][0], source)
            for destination, (source, writable) in expected.items()
        )

    @staticmethod
    def _mount_source_matches(actual: str, expected: Path) -> bool:
        normalized = str(expected).replace("\\", "/").rstrip("/").casefold()
        variants = {normalized}
        drive_match = re.match(r"^([a-z]):/(.*)$", normalized)
        if drive_match:
            drive, tail = drive_match.groups()
            variants.update(
                {
                    f"/host_mnt/{drive}/{tail}",
                    f"/run/desktop/mnt/host/{drive}/{tail}",
                    f"/mnt/host/{drive}/{tail}",
                }
            )
        return actual.replace("\\", "/").rstrip("/").casefold() in variants

    @classmethod
    def _valid_tmpfs(cls, value: object) -> bool:
        if not isinstance(value, dict):
            return False
        options = str(value.get("/tmp") or "")
        parts = {part.strip().casefold() for part in options.split(",") if part.strip()}
        if not {"rw", "noexec", "nosuid"}.issubset(parts):
            return False
        size = next((part.split("=", 1)[1] for part in parts if part.startswith("size=")), None)
        return size is not None and cls._parse_size(size) == cls._parse_size("64m")

    @staticmethod
    def _parse_size(value: str) -> int:
        match = re.fullmatch(r"(\d+(?:\.\d+)?)([bkmg]?)", str(value).strip().casefold())
        if match is None:
            raise ValueError(f"invalid sandbox size: {value}")
        number = float(match.group(1))
        multiplier = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[
            match.group(2)
        ]
        return int(number * multiplier)

    @staticmethod
    def _mount_value(source: str | Path, destination: str, *, readonly: bool) -> str:
        resolved = str(Path(source).resolve())
        if "," in resolved:
            raise WorkspaceViolation("sandbox mount source cannot contain a comma")
        suffix = ",readonly" if readonly else ""
        return f"type=bind,src={resolved},dst={destination}{suffix}"

    @staticmethod
    def _valid_virtual_cwd(cwd: PurePosixPath) -> bool:
        value = cwd.as_posix()
        return value == "/mnt/user-data" or value.startswith("/mnt/user-data/") or value == "/mnt/skills" or value.startswith("/mnt/skills/")


def create_sandbox_provider(name: str, **kwargs):
    normalized = str(name).strip().lower()
    if normalized == "local":
        allowed = {key: kwargs[key] for key in ("runner", "max_output_bytes") if key in kwargs}
        return LocalSandboxProvider(**allowed)
    if normalized == "docker":
        return DockerSandboxProvider(**kwargs)
    raise ValueError(f"unknown sandbox provider: {name}")
