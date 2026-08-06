from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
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
from app.services.codeagent_sandbox_paths import SandboxResolvedPath
from app.services.codeagent_sandbox_transfer import Base64ChunkWriter, SandboxTransportError
from app.services.codeagent_workspace import WorkspaceBoundary, WorkspaceViolation


Runner = Any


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
        output = truncate_command_output(stdout, stderr, max_bytes=self.max_output_bytes)
        return SandboxResult(
            returncode=returncode,
            stdout=output.stdout,
            stderr=output.stderr,
            timed_out=timed_out,
            output_truncated=output.truncated,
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
            truncation_mode=output.mode,
            original_output_bytes=output.original_bytes,
        )

    def read_file(
        self,
        session: SandboxSession,
        path: SandboxResolvedPath,
        max_bytes: int,
    ) -> SandboxFileRead:
        relative = path.mount.boundary.relative_path(path.host_path)
        result = path.mount.boundary.read_bytes_head(relative, max_bytes=max_bytes)
        return SandboxFileRead(
            content=result.content,
            original_bytes=result.original_bytes,
            sha256=result.sha256,
            truncated=result.truncated,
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
            [
                "inspect",
                "--format",
                '{{ index .Config.Labels "codeagent.sandbox.binding" }}|{{ index .Config.Labels "codeagent.sandbox.spec" }}|{{.State.Running}}',
                container_name,
            ],
            timeout=10,
            check=False,
        )
        running = False
        if inspected.returncode == 0:
            parts = str(inspected.stdout or "").strip().split("|")
            if len(parts) != 3 or parts[0] != binding or parts[1] != spec_hash:
                raise SandboxTransportError("existing sandbox container identity does not match")
            running = parts[2].casefold() == "true"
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
            stderr = LocalSandboxProvider._decode_timeout(exc.stderr) or "Sandbox command timed out."
            timed_out = True
            self._restart_after_timeout(session.session_id)
        output = truncate_command_output(stdout, stderr, max_bytes=self.max_output_bytes)
        return SandboxResult(
            returncode=returncode,
            stdout=output.stdout,
            stderr=output.stderr,
            timed_out=timed_out,
            output_truncated=output.truncated,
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
            truncation_mode=output.mode,
            original_output_bytes=output.original_bytes,
        )

    def read_file(
        self,
        session: SandboxSession,
        path: SandboxResolvedPath,
        max_bytes: int,
    ) -> SandboxFileRead:
        return LocalSandboxProvider(max_output_bytes=self.max_output_bytes).read_file(
            session,
            path,
            max_bytes,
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
            self._run_docker(["stop", "--time", "0", container_name], timeout=10, check=False)
            self._run_docker(["start", container_name], timeout=30, check=False)
        except Exception:
            pass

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
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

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
