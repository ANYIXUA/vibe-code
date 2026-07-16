from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.services.codeagent_workspace import WorkspaceBoundary, WorkspaceViolation


SENSITIVE_ENV_PATTERN = re.compile(
    r"(?:API[_-]?KEY|AUTH|CREDENTIAL|DATABASE_URL|MODEL_|PASSWORD|POSTGRES|PRIVATE[_-]?KEY|"
    r"QWEN|REDIS|SECRET|TOKEN)",
    re.IGNORECASE,
)
SAFE_PARENT_ENV_KEYS = {
    "LANG",
    "LC_ALL",
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "WINDIR",
}
SAFE_EXPLICIT_ENV_KEYS = {
    "CI",
    "CODEAGENT_GOLDEN_OFFLINE",
    "GIT_CONFIG_NOSYSTEM",
    "HOME",
    "NO_PROXY",
    "PYTHONHASHSEED",
}


Runner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    output_truncated: bool
    output_sha256: str
    duration_ms: int
    sandbox_policy: dict[str, object]

    @property
    def succeeded(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class SandboxBackend:
    """Execute an argv-only command locally for development or in a locked-down container."""

    def __init__(
        self,
        *,
        workspace: WorkspaceBoundary,
        mode: str = "local",
        image: str = "codeagent-sandbox:local",
        container_runtime: str = "docker",
        runner: Runner = subprocess.run,
        max_output_bytes: int = 65536,
        memory_limit: str = "512m",
        cpu_limit: str = "1.0",
        pids_limit: int = 64,
        run_as_user: str = "65532:65532",
    ) -> None:
        normalized_mode = mode.strip().lower()
        if normalized_mode not in {"local", "docker"}:
            raise ValueError("sandbox mode must be local or docker")
        if max_output_bytes < 256:
            raise ValueError("max_output_bytes must be at least 256")
        if pids_limit < 1:
            raise ValueError("pids_limit must be positive")
        self.workspace = workspace
        self.mode = normalized_mode
        self.image = image
        self.container_runtime = container_runtime
        self.runner = runner
        self.max_output_bytes = max_output_bytes
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.pids_limit = pids_limit
        self.run_as_user = run_as_user

    def execute(
        self,
        argv: Sequence[str],
        cwd: str | Path,
        timeout: float,
        env: Mapping[str, str] | None,
    ) -> SandboxResult:
        command = self._validate_argv(argv)
        if timeout <= 0:
            raise ValueError("sandbox timeout must be positive")
        relative_cwd, host_cwd = self._resolve_cwd(cwd)
        sanitized_env = self._sanitized_environment(env or {})
        container_name: str | None = None
        if self.mode == "docker":
            container_name = f"codeagent-sandbox-{uuid.uuid4().hex[:12]}"
            effective_argv = self._docker_argv(
                command,
                relative_cwd=relative_cwd,
                container_name=container_name,
            )
            execution_cwd = self.workspace.root
        else:
            effective_argv = command
            execution_cwd = host_cwd

        started_at = time.perf_counter()
        run_kwargs: dict[str, Any] = {
            "cwd": str(execution_cwd),
            "env": sanitized_env,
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
            run_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            completed = self.runner(effective_argv, **run_kwargs)
            returncode = int(completed.returncode)
            stdout = str(completed.stdout or "")
            stderr = str(completed.stderr or "")
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            returncode = 124
            stdout = self._decode_timeout_output(exc.stdout)
            stderr = self._decode_timeout_output(exc.stderr) or "Sandbox command timed out."
            timed_out = True
            if container_name is not None:
                self._cleanup_container(container_name, sanitized_env)

        stdout, stderr, truncated, digest = self._bound_output(stdout, stderr)
        return SandboxResult(
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            output_truncated=truncated,
            output_sha256=digest,
            duration_ms=int((time.perf_counter() - started_at) * 1000),
            sandbox_policy={
                "mode": self.mode,
                "network": "none" if self.mode == "docker" else "development-host",
                "shell": False,
                "run_as_user": self.run_as_user if self.mode == "docker" else "current-user",
                "memory_limit": self.memory_limit if self.mode == "docker" else None,
                "cpu_limit": self.cpu_limit if self.mode == "docker" else None,
                "pids_limit": self.pids_limit if self.mode == "docker" else None,
                "credentials_forwarded": False,
            },
        )

    def _docker_argv(
        self,
        command: list[str],
        *,
        relative_cwd: str,
        container_name: str,
    ) -> list[str]:
        container_cwd = "/workspace" if relative_cwd == "." else f"/workspace/{relative_cwd}"
        mount = f"type=bind,src={self.workspace.root},dst=/workspace,readonly"
        return [
            self.container_runtime,
            "run",
            "--rm",
            "--name",
            container_name,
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
            container_cwd,
            "--mount",
            mount,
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
            *command,
        ]

    def _resolve_cwd(self, cwd: str | Path) -> tuple[str, Path]:
        candidate = Path(cwd)
        if candidate.is_absolute():
            relative = self.workspace.relative_path(candidate) or "."
            resolved = self.workspace.resolve(relative, must_exist=True)
        else:
            relative = candidate.as_posix() or "."
            resolved = self.workspace.resolve(relative, must_exist=True)
            relative = self.workspace.relative_path(resolved) or "."
        if not resolved.is_dir():
            raise WorkspaceViolation("sandbox cwd must be a workspace directory")
        return relative, resolved

    @staticmethod
    def _validate_argv(argv: Sequence[str]) -> list[str]:
        if not argv or len(argv) > 128:
            raise ValueError("sandbox argv must contain between 1 and 128 entries")
        command: list[str] = []
        for item in argv:
            if not isinstance(item, str) or not item or "\x00" in item or len(item) > 4000:
                raise ValueError("sandbox argv contains an invalid entry")
            command.append(item)
        return command

    @staticmethod
    def _sanitized_environment(explicit: Mapping[str, str]) -> dict[str, str]:
        sanitized = {
            key: value
            for key, value in os.environ.items()
            if key.upper() in SAFE_PARENT_ENV_KEYS and not SENSITIVE_ENV_PATTERN.search(key)
        }
        for key, value in explicit.items():
            normalized = str(key).upper()
            if normalized not in SAFE_EXPLICIT_ENV_KEYS or SENSITIVE_ENV_PATTERN.search(normalized):
                continue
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

    def _cleanup_container(self, container_name: str, env: dict[str, str]) -> None:
        cleanup_kwargs: dict[str, Any] = {
            "cwd": str(self.workspace.root),
            "env": env,
            "capture_output": True,
            "stdin": subprocess.DEVNULL,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "check": False,
            "timeout": 10,
            "shell": False,
        }
        if sys.platform == "win32":
            cleanup_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            self.runner(
                [self.container_runtime, "rm", "--force", container_name],
                **cleanup_kwargs,
            )
        except Exception:
            pass

    def _bound_output(self, stdout: str, stderr: str) -> tuple[str, str, bool, str]:
        combined = (stdout + "\n" + stderr).encode("utf-8", errors="replace")
        digest = hashlib.sha256(combined).hexdigest()
        if len(combined) <= self.max_output_bytes:
            return stdout, stderr, False, digest
        marker = f"\n[output truncated; sha256:{digest}]"
        budget = max(0, self.max_output_bytes - len(marker.encode("utf-8")))
        bounded = combined[:budget].decode("utf-8", errors="ignore") + marker
        return bounded, "", True, digest

    @staticmethod
    def _decode_timeout_output(value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return str(value)
