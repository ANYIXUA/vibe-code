from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from app.services.codeagent_sandbox import (
    SAFE_EXPLICIT_ENV_KEYS,
    SAFE_PARENT_ENV_KEYS,
    SENSITIVE_ENV_PATTERN,
    SandboxAcquireSpec,
    SandboxCommand,
    SandboxDeadlineExhausted,
    SandboxFileRead,
    SandboxFileWrite,
    SandboxOutput,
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
    timed_out: bool
    output_limit_exceeded: bool
    output: SandboxOutput

    @property
    def stdout(self) -> str:
        return self.output.stdout

    @property
    def stderr(self) -> str:
        return self.output.stderr


@dataclass
class _StreamingChannelCapture:
    retain_bytes: int
    exact_limit: int = 0
    byte_count: int = 0
    head: bytearray = field(default_factory=bytearray)
    tail: bytearray = field(default_factory=bytearray)
    exact: bytearray | None = field(default_factory=bytearray)
    digest: Any = field(default_factory=hashlib.sha256)

    def update(self, payload: bytes) -> None:
        self.byte_count += len(payload)
        self.digest.update(payload)
        if self.exact is not None:
            if len(self.exact) + len(payload) <= self.exact_limit:
                self.exact.extend(payload)
            else:
                self.exact = None
        if len(self.head) < self.retain_bytes:
            self.head.extend(payload[: self.retain_bytes - len(self.head)])
        self.tail.extend(payload)
        if len(self.tail) > self.retain_bytes:
            del self.tail[: len(self.tail) - self.retain_bytes]

    @property
    def sha256(self) -> str:
        return self.digest.hexdigest()

    def complete_payload(self) -> bytes | None:
        if self.byte_count <= len(self.head):
            return bytes(self.head[: self.byte_count])
        return None

    def exact_payload(self) -> bytes | None:
        if self.exact is not None and len(self.exact) == self.byte_count:
            return bytes(self.exact)
        return None


@dataclass(frozen=True)
class _DockerImageIdentity:
    image_id: str
    environment: tuple[str, ...]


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
    """Continuously drain pipes into fixed head/tail buffers and kill on overflow."""

    capture_limit = max(1_048_576, max_output_bytes * 16)
    started = time.monotonic()
    timed_out = False
    limit_event = threading.Event()
    allow_final_drain = threading.Event()
    capture_lock = threading.Lock()
    total_captured = 0
    stdout_capture = _StreamingChannelCapture(max_output_bytes)
    stderr_capture = _StreamingChannelCapture(
        max_output_bytes,
        exact_limit=capture_limit * 2,
    )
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

    process = subprocess.Popen(
        list(argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **popen_kwargs,
    )

    def drain(stream, channel: _StreamingChannelCapture) -> None:
        nonlocal total_captured
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    return
                with capture_lock:
                    channel.update(chunk)
                    total_captured += len(chunk)
                    over_limit = total_captured > capture_limit
                if over_limit:
                    limit_event.set()
                if limit_event.is_set():
                    allow_final_drain.wait()
        finally:
            stream.close()

    assert process.stdout is not None and process.stderr is not None
    readers = [
        threading.Thread(
            target=drain,
            args=(process.stdout, stdout_capture),
            name="sandbox-stdout-drain",
            daemon=True,
        ),
        threading.Thread(
            target=drain,
            args=(process.stderr, stderr_capture),
            name="sandbox-stderr-drain",
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()

    while process.poll() is None:
        if limit_event.wait(timeout=0.005):
            _terminate_process_tree(process)
            break
        if time.monotonic() - started >= timeout:
            timed_out = True
            _terminate_process_tree(process)
            break
    if process.poll() is None:
        process.wait(timeout=5)
    allow_final_drain.set()
    for reader in readers:
        reader.join(timeout=5)
        if reader.is_alive():
            raise SandboxTransportError("sandbox output drain did not terminate")

    output_limit_exceeded = limit_event.is_set()
    output = _format_streaming_output(
        stdout_capture,
        stderr_capture,
        max_bytes=max_output_bytes,
    )

    if timed_out:
        returncode = 124
    elif output_limit_exceeded:
        returncode = 125
    else:
        returncode = int(process.returncode or 0)
    return _ProcessCapture(
        returncode=returncode,
        timed_out=timed_out,
        output_limit_exceeded=output_limit_exceeded,
        output=output,
    )


def _format_streaming_output(
    stdout: _StreamingChannelCapture,
    stderr: _StreamingChannelCapture,
    *,
    max_bytes: int,
) -> SandboxOutput:
    stdout_full = stdout.complete_payload()
    stderr_full = stderr.complete_payload()
    original_bytes = stdout.byte_count + 1 + stderr.byte_count
    if (
        original_bytes <= max_bytes
        and stdout_full is not None
        and stderr_full is not None
    ):
        combined = stdout_full + b"\n" + stderr_full
        return SandboxOutput(
            stdout=stdout_full.decode("utf-8", errors="replace"),
            stderr=stderr_full.decode("utf-8", errors="replace"),
            truncated=False,
            mode=None,
            original_bytes=original_bytes,
            sha256=hashlib.sha256(combined).hexdigest(),
        )

    exact_stderr = stderr.exact_payload()
    if exact_stderr is None:
        raise SandboxTransportError("sandbox stderr exceeded the bounded digest buffer")
    combined_hasher = stdout.digest.copy()
    combined_hasher.update(b"\n")
    combined_hasher.update(exact_stderr)
    output_digest = combined_hasher.hexdigest()
    total_channels = stdout.byte_count + stderr.byte_count
    if stderr.byte_count == 0:
        stdout_budget, stderr_budget = max_bytes, 0
    elif stdout.byte_count == 0:
        stdout_budget, stderr_budget = 0, max_bytes
    elif stdout.byte_count <= max_bytes // 4:
        stdout_budget, stderr_budget = stdout.byte_count, max_bytes - stdout.byte_count
    elif stderr.byte_count <= max_bytes // 4:
        stderr_budget, stdout_budget = stderr.byte_count, max_bytes - stderr.byte_count
    else:
        stdout_budget = max(1, int(max_bytes * stdout.byte_count / total_channels))
        stderr_budget = max_bytes - stdout_budget
    return SandboxOutput(
        stdout=_render_streaming_channel(stdout, stdout_budget),
        stderr=_render_streaming_channel(stderr, stderr_budget),
        truncated=True,
        mode="middle",
        original_bytes=original_bytes,
        sha256=output_digest,
    )


def _render_streaming_channel(channel: _StreamingChannelCapture, budget: int) -> str:
    if budget <= 0 or channel.byte_count == 0:
        return ""
    complete = channel.complete_payload()
    if complete is not None and len(complete) <= budget:
        return complete.decode("utf-8", errors="replace")
    marker = (
        f"\n[... output omitted; bytes:{channel.byte_count}; "
        f"sha256:{channel.sha256} ...]\n"
    ).encode("utf-8")
    if budget <= len(marker):
        return marker[:budget].decode("utf-8", errors="ignore")
    content_budget = budget - len(marker)
    head_budget = int(content_budget * 0.6)
    tail_budget = content_budget - head_budget
    head = bytes(channel.head[:head_budget]).decode("utf-8", errors="ignore")
    tail = bytes(channel.tail[-tail_budget:]).decode("utf-8", errors="ignore")
    return head + marker.decode("utf-8") + tail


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
        if spec.deadline_monotonic is not None and time.monotonic() >= spec.deadline_monotonic:
            raise SandboxDeadlineExhausted(
                "sandbox MCP deadline expired before local acquire"
            )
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
        streamed_output: SandboxOutput | None = None
        if self.runner is subprocess.run:
            captured = _run_bounded_process(
                argv,
                cwd=execution_cwd,
                env=env,
                timeout=command.timeout,
                max_output_bytes=self.max_output_bytes,
            )
            returncode = captured.returncode
            streamed_output = captured.output
            stdout = streamed_output.stdout
            stderr = streamed_output.stderr
            timed_out = captured.timed_out
            output_limit_exceeded = captured.output_limit_exceeded
            captured_output_bytes = streamed_output.original_bytes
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
        if streamed_output is None and timed_out and not stderr:
            stderr = "Sandbox command timed out."
        if streamed_output is None and output_limit_exceeded and not stderr:
            stderr = "Sandbox command exceeded the output capture limit."
        output = streamed_output or truncate_command_output(
            stdout,
            stderr,
            max_bytes=self.max_output_bytes,
        )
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
        deadline_monotonic: float | None = None,
    ) -> SandboxFileRead:
        self._require_file_deadline(deadline_monotonic)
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
        *,
        deadline_monotonic: float | None = None,
    ) -> SandboxFileWrite:
        self._require_file_deadline(deadline_monotonic)
        if not path.writable:
            raise WorkspaceViolation("sandbox mount is read only")
        relative = path.mount.boundary.relative_path(path.host_path)
        result = path.mount.boundary.write_bytes_atomic(relative, bytes(content))
        return SandboxFileWrite(bytes_written=result.bytes_written, sha256=result.after_sha256)

    def release(self, session: SandboxSession) -> None:
        return None

    @staticmethod
    def _require_file_deadline(deadline_monotonic: float | None) -> None:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            raise SandboxDeadlineExhausted(
                "sandbox MCP deadline expired during file operation"
            )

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
        image_identity = self._inspect_image_identity(spec)
        spec_hash = self._spec_hash(spec, image_id=image_identity.image_id)
        creation_attempted = False
        try:
            inspected = self._run_docker(
                ["inspect", container_name],
                timeout=self._acquire_timeout(spec, 10),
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
                    image_identity=image_identity,
                )
            else:
                creation_attempted = True
                self._create_container(spec, container_name, spec_hash)
            if not running:
                self._run_docker(
                    ["start", container_name],
                    timeout=self._acquire_timeout(spec, 30),
                )
        except Exception:
            if creation_attempted:
                try:
                    self._run_docker(
                        ["rm", "--force", container_name],
                        timeout=self._cleanup_timeout(spec, 10),
                        check=False,
                    )
                except Exception:
                    pass
            raise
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
        streamed_output: SandboxOutput | None = None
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
            streamed_output = captured.output
            stdout = streamed_output.stdout
            stderr = streamed_output.stderr
            timed_out = captured.timed_out
            output_limit_exceeded = captured.output_limit_exceeded
            captured_output_bytes = streamed_output.original_bytes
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
        if streamed_output is None and timed_out and not stderr:
            stderr = "Sandbox command timed out."
        if streamed_output is None and output_limit_exceeded and not stderr:
            stderr = "Sandbox command exceeded the output capture limit."
        output = streamed_output or truncate_command_output(
            stdout,
            stderr,
            max_bytes=self.max_output_bytes,
        )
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
        deadline_monotonic: float | None = None,
    ) -> SandboxFileRead:
        return LocalSandboxProvider(max_output_bytes=self.max_output_bytes).read_file(
            session,
            path,
            max_bytes,
            line_start=line_start,
            max_lines=max_lines,
            deadline_monotonic=deadline_monotonic,
        )

    def write_file(
        self,
        session: SandboxSession,
        path: SandboxResolvedPath,
        content: bytes,
        *,
        deadline_monotonic: float | None = None,
    ) -> SandboxFileWrite:
        writer = Base64ChunkWriter(
            lambda argv, input_text=None: self._control_exec(
                session,
                argv,
                input_text=input_text,
                deadline_monotonic=deadline_monotonic,
            ),
            chunk_bytes=self.transfer_chunk_bytes,
            cleanup_runner=lambda argv, input_text=None: self._control_exec(
                session,
                argv,
                input_text=input_text,
                deadline_monotonic=deadline_monotonic,
                cleanup=True,
            ),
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
            timeout=self._acquire_timeout(spec, 30),
        )

    @staticmethod
    def _acquire_timeout(spec: SandboxAcquireSpec, maximum: float) -> float:
        if spec.deadline_monotonic is None:
            return maximum
        remaining = spec.deadline_monotonic - time.monotonic() - 15.0
        if remaining <= 0:
            raise SandboxDeadlineExhausted(
                "sandbox MCP deadline has no remaining provider cleanup budget"
            )
        return min(maximum, max(0.1, remaining))

    @staticmethod
    def _cleanup_timeout(spec: SandboxAcquireSpec, maximum: float) -> float:
        if spec.deadline_monotonic is None:
            return maximum
        return min(maximum, max(0.1, spec.deadline_monotonic - time.monotonic()))

    def _control_exec(
        self,
        session: SandboxSession,
        argv: Sequence[str],
        *,
        input_text: str | None,
        deadline_monotonic: float | None,
        cleanup: bool = False,
    ):
        command = ["exec"]
        if input_text is not None:
            command.append("-i")
        command.extend(["--workdir", "/mnt/user-data", session.session_id, *_validated_argv(argv)])
        timeout = (
            self._file_cleanup_timeout(deadline_monotonic, 15)
            if cleanup
            else self._file_operation_timeout(deadline_monotonic, 30)
        )
        return self._run_docker(
            command,
            timeout=timeout,
            input_text=input_text,
            check=False,
        )

    @staticmethod
    def _file_operation_timeout(
        deadline_monotonic: float | None,
        maximum: float,
    ) -> float:
        if deadline_monotonic is None:
            return maximum
        remaining = deadline_monotonic - time.monotonic() - 15.0
        if remaining <= 0:
            raise SandboxDeadlineExhausted(
                "sandbox MCP deadline has no remaining file-operation cleanup budget"
            )
        return min(maximum, max(0.1, remaining))

    @staticmethod
    def _file_cleanup_timeout(
        deadline_monotonic: float | None,
        maximum: float,
    ) -> float:
        if deadline_monotonic is None:
            return maximum
        return min(maximum, max(0.1, deadline_monotonic - time.monotonic()))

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

    def _inspect_image_identity(self, spec: SandboxAcquireSpec) -> _DockerImageIdentity:
        inspected = self._run_docker(
            ["image", "inspect", self.image],
            timeout=self._acquire_timeout(spec, 10),
            check=False,
        )
        if int(inspected.returncode) != 0:
            raise SandboxTransportError(
                str(inspected.stderr or "sandbox image inspect failed").strip()
            )
        try:
            documents = json.loads(str(inspected.stdout or ""))
            document = documents[0]
            image_id = str(document["Id"])
            config = document.get("Config") or {}
            environment = tuple(str(value) for value in config.get("Env") or [])
        except (IndexError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise SandboxTransportError("sandbox image inspect response is invalid") from exc
        if not image_id:
            raise SandboxTransportError("sandbox image inspect response has no image ID")
        seen_environment_keys: set[str] = set()
        for entry in environment:
            key, separator, _value = entry.partition("=")
            if (
                not separator
                or not key
                or key in seen_environment_keys
                or (SENSITIVE_ENV_PATTERN.search(key) and key != "GPG_KEY")
            ):
                raise SandboxTransportError(
                    "sandbox image environment contains an unapproved or sensitive entry"
                )
            seen_environment_keys.add(key)
        return _DockerImageIdentity(image_id=image_id, environment=environment)

    def _spec_hash(self, spec: SandboxAcquireSpec, *, image_id: str) -> str:
        payload = "|".join(
            [
                self.image,
                image_id,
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
        image_identity: _DockerImageIdentity,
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
            "image ID": document.get("Image") == image_identity.image_id,
            "user": config.get("User") == self.run_as_user,
            "workdir": config.get("WorkingDir") == "/mnt/user-data",
            "network": host.get("NetworkMode") == "none",
            "readonly rootfs": host.get("ReadonlyRootfs") is True,
            "capabilities": {str(value).casefold() for value in host.get("CapDrop") or []}
            == {"all"},
            "added capabilities": not (host.get("CapAdd") or []),
            "no-new-privileges": any(
                str(value).casefold() in {"no-new-privileges", "no-new-privileges:true"}
                for value in host.get("SecurityOpt") or []
            ),
            "privileged": host.get("Privileged") is False,
            "devices": not (host.get("Devices") or [])
            and not (host.get("DeviceRequests") or [])
            and not (host.get("DeviceCgroupRules") or []),
            "pids limit": int(host.get("PidsLimit") or 0) == self.pids_limit,
            "memory limit": int(host.get("Memory") or 0) == self._parse_size(self.memory_limit),
            "cpu limit": int(host.get("NanoCpus") or 0)
            == int(float(self.cpu_limit) * 1_000_000_000),
            "tmpfs": self._valid_tmpfs(host.get("Tmpfs")),
            "mounts": self._valid_mounts(mounts, spec),
            "environment": self._valid_container_environment(
                config.get("Env"),
                image_identity.environment,
            ),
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
            if not isinstance(mount, dict):
                return False
            mount_type = str(mount.get("Type") or "")
            destination = str(mount.get("Destination") or "")
            if mount_type == "tmpfs" and destination == "/tmp":
                continue
            if mount_type != "bind" or destination not in expected:
                return False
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
    def _valid_container_environment(
        value: object,
        image_environment: tuple[str, ...],
    ) -> bool:
        if not isinstance(value, list):
            return False

        def parse(entries: Sequence[str]) -> dict[str, str] | None:
            parsed: dict[str, str] = {}
            for entry in entries:
                key, separator, item = str(entry).partition("=")
                if not separator or not key or key in parsed:
                    return None
                if SENSITIVE_ENV_PATTERN.search(key) and key != "GPG_KEY":
                    return None
                parsed[key] = item
            return parsed

        expected = parse(image_environment)
        actual = parse([str(entry) for entry in value])
        if expected is None or actual is None:
            return False
        expected.update(
            {
                "HOME": "/tmp",
                "CI": "1",
                "CODEAGENT_GOLDEN_OFFLINE": "1",
                "PYTHONPYCACHEPREFIX": "/tmp/pycache",
            }
        )
        return actual == expected

    @staticmethod
    def _mount_source_matches(actual: str, expected: Path) -> bool:
        normalized = str(expected).replace("\\", "/").rstrip("/")
        actual_normalized = actual.replace("\\", "/").rstrip("/")
        drive_match = re.match(r"^([A-Za-z]):/(.*)$", normalized)
        if drive_match is None:
            return actual_normalized == normalized

        normalized = normalized.casefold()
        actual_normalized = actual_normalized.casefold()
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
        return actual_normalized in variants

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
