from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Protocol, runtime_checkable

from app.services.codeagent_sandbox_paths import SandboxMountTable, SandboxResolvedPath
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
    truncation_mode: str | None = None
    original_output_bytes: int = 0

    @property
    def succeeded(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class SandboxExecutionContext:
    task_id: str
    parent_task_id: str | None
    sandbox_binding_id: str
    tenant_id: str


@dataclass(frozen=True)
class SandboxAcquireSpec:
    context: SandboxExecutionContext
    user_data_root: Path
    skills_root: Path


@dataclass(frozen=True)
class SandboxCommand:
    argv: tuple[str, ...]
    cwd: PurePosixPath
    timeout: float
    env: Mapping[str, str]


@dataclass(frozen=True)
class SandboxSession:
    provider: str
    session_id: str
    binding_id: str
    user_data_root: Path
    skills_root: Path
    python_executable: str = "python"
    npm_executable: str = "npm"


@dataclass(frozen=True)
class SandboxFileRead:
    content: bytes
    original_bytes: int
    sha256: str
    truncated: bool


@dataclass(frozen=True)
class SandboxFileWrite:
    bytes_written: int
    sha256: str


@runtime_checkable
class SandboxProvider(Protocol):
    name: str

    def acquire(self, spec: SandboxAcquireSpec) -> SandboxSession: ...

    def execute(self, session: SandboxSession, command: SandboxCommand) -> SandboxResult: ...

    def read_file(
        self,
        session: SandboxSession,
        path: SandboxResolvedPath,
        max_bytes: int,
    ) -> SandboxFileRead: ...

    def write_file(
        self,
        session: SandboxSession,
        path: SandboxResolvedPath,
        content: bytes,
    ) -> SandboxFileWrite: ...

    def release(self, session: SandboxSession) -> None: ...


@dataclass(frozen=True)
class SandboxOutput:
    stdout: str
    stderr: str
    truncated: bool
    mode: str | None
    original_bytes: int
    sha256: str


@dataclass(frozen=True)
class SandboxTextWindow:
    lines: tuple[str, ...]
    line_start: int
    line_end: int
    content_truncated: bool
    truncation_mode: str | None
    next_line_start: int | None
    original_file_bytes: int
    content_sha256: str


def _utf8_prefix(payload: bytes, budget: int) -> str:
    return payload[: max(0, budget)].decode("utf-8", errors="ignore")


def _utf8_suffix(payload: bytes, budget: int) -> str:
    return payload[-max(0, budget) :].decode("utf-8", errors="ignore") if budget else ""


def _truncate_text_middle(text: str, budget: int, digest: str) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= budget:
        return text
    marker_template = "\n[... {omitted} output bytes omitted; sha256:{digest} ...]\n"
    marker = marker_template.format(omitted=len(encoded), digest=digest)
    marker_bytes = marker.encode("utf-8")
    if budget <= len(marker_bytes):
        return _utf8_prefix(marker_bytes, budget)
    content_budget = budget - len(marker_bytes)
    head_budget = int(content_budget * 0.6)
    tail_budget = content_budget - head_budget
    omitted = max(0, len(encoded) - head_budget - tail_budget)
    marker = marker_template.format(omitted=omitted, digest=digest)
    marker_bytes = marker.encode("utf-8")
    content_budget = max(0, budget - len(marker_bytes))
    head_budget = int(content_budget * 0.6)
    tail_budget = content_budget - head_budget
    return _utf8_prefix(encoded, head_budget) + marker + _utf8_suffix(encoded, tail_budget)


def truncate_command_output(stdout: str, stderr: str, *, max_bytes: int) -> SandboxOutput:
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    combined = (stdout + "\n" + stderr).encode("utf-8", errors="replace")
    digest = hashlib.sha256(combined).hexdigest()
    if len(combined) <= max_bytes:
        return SandboxOutput(
            stdout=stdout,
            stderr=stderr,
            truncated=False,
            mode=None,
            original_bytes=len(combined),
            sha256=digest,
        )

    stdout_bytes = len(stdout.encode("utf-8", errors="replace"))
    stderr_bytes = len(stderr.encode("utf-8", errors="replace"))
    if not stderr:
        stdout_budget, stderr_budget = max_bytes, 0
    elif not stdout:
        stdout_budget, stderr_budget = 0, max_bytes
    elif stdout_bytes <= max_bytes // 4:
        stdout_budget, stderr_budget = stdout_bytes, max_bytes - stdout_bytes
    elif stderr_bytes <= max_bytes // 4:
        stderr_budget, stdout_budget = stderr_bytes, max_bytes - stderr_bytes
    else:
        channel_total = stdout_bytes + stderr_bytes
        stdout_budget = max(1, int(max_bytes * stdout_bytes / channel_total))
        stderr_budget = max_bytes - stdout_budget
    return SandboxOutput(
        stdout=_truncate_text_middle(stdout, stdout_budget, digest),
        stderr=_truncate_text_middle(stderr, stderr_budget, digest),
        truncated=True,
        mode="middle",
        original_bytes=len(combined),
        sha256=digest,
    )


def read_text_head(
    content: bytes,
    *,
    line_start: int,
    max_lines: int,
    max_bytes: int,
) -> SandboxTextWindow:
    if line_start < 1 or max_lines < 1 or max_bytes < 1:
        raise ValueError("read window bounds must be positive")
    text_lines = content.decode("utf-8", errors="replace").splitlines()
    selected: list[str] = []
    used = 0
    for line in text_lines[line_start - 1 : line_start - 1 + max_lines]:
        encoded = (line + "\n").encode("utf-8", errors="replace")
        if used + len(encoded) > max_bytes:
            if not selected:
                selected.append(_utf8_prefix(encoded, max_bytes).rstrip("\r\n"))
            break
        selected.append(line)
        used += len(encoded)
    line_end = line_start + len(selected) - 1 if selected else line_start - 1
    has_more = line_end < len(text_lines)
    return SandboxTextWindow(
        lines=tuple(selected),
        line_start=line_start,
        line_end=line_end,
        content_truncated=has_more,
        truncation_mode="head" if has_more else None,
        next_line_start=line_end + 1 if has_more else None,
        original_file_bytes=len(content),
        content_sha256=hashlib.sha256(content).hexdigest(),
    )


SandboxSpecFactory = Callable[[SandboxExecutionContext], SandboxAcquireSpec]


@dataclass
class _SandboxLeaseState:
    binding_id: str
    tenant_id: str
    lock: threading.RLock = field(default_factory=threading.RLock)
    session: SandboxSession | None = None
    mounts: SandboxMountTable | None = None
    active_count: int = 0
    last_used: float = field(default_factory=time.monotonic)


class SandboxLease:
    """A serialized, provider-neutral view of one task-tree sandbox."""

    def __init__(
        self,
        *,
        manager: "SandboxLeaseManager",
        state: _SandboxLeaseState,
        context: SandboxExecutionContext,
    ) -> None:
        self._manager = manager
        self._state = state
        self.context = context
        self._closed = False

    @property
    def session(self) -> SandboxSession:
        if self._closed or self._state.session is None:
            raise RuntimeError("sandbox lease is not active")
        return self._state.session

    @property
    def mounts(self) -> SandboxMountTable:
        if self._closed or self._state.mounts is None:
            raise RuntimeError("sandbox lease is not active")
        return self._state.mounts

    def execute(self, command: SandboxCommand) -> SandboxResult:
        return self._manager.provider.execute(self.session, command)

    def read_file(self, path: str | Path, *, max_bytes: int) -> SandboxFileRead:
        resolved = self.mounts.resolve(path, must_exist=True)
        return self._manager.provider.read_file(self.session, resolved, max_bytes)

    def write_file(self, path: str | Path, content: bytes) -> SandboxFileWrite:
        resolved = self.mounts.resolve(path, for_write=True, must_exist=False)
        return self._manager.provider.write_file(self.session, resolved, bytes(content))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._manager._return_lease(self._state)

    def __enter__(self) -> "SandboxLease":
        if self._closed:
            raise RuntimeError("sandbox lease is already closed")
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.close()


class SandboxLeaseManager:
    """Lazily acquire and safely reuse one provider session per task tree."""

    def __init__(
        self,
        *,
        provider: SandboxProvider,
        spec_factory: SandboxSpecFactory,
        idle_ttl_seconds: float,
        start_reaper: bool = True,
        reap_interval_seconds: float | None = None,
    ) -> None:
        if idle_ttl_seconds <= 0:
            raise ValueError("sandbox idle TTL must be positive")
        self.provider = provider
        self.spec_factory = spec_factory
        self.idle_ttl_seconds = float(idle_ttl_seconds)
        self._states: dict[str, _SandboxLeaseState] = {}
        self._registry_lock = threading.RLock()
        self._closed = False
        self._stop = threading.Event()
        self._reaper: threading.Thread | None = None
        if start_reaper:
            interval = (
                float(reap_interval_seconds)
                if reap_interval_seconds is not None
                else min(30.0, max(0.1, self.idle_ttl_seconds / 2))
            )
            if interval <= 0:
                raise ValueError("sandbox reap interval must be positive")
            self._reaper = threading.Thread(
                target=self._reap_loop,
                args=(interval,),
                name="codeagent-sandbox-reaper",
                daemon=True,
            )
            self._reaper.start()

    def acquire(self, context: SandboxExecutionContext) -> SandboxLease:
        self._validate_context(context)
        with self._registry_lock:
            if self._closed:
                raise RuntimeError("sandbox lease manager is closed")
            state = self._states.get(context.sandbox_binding_id)
            if state is None:
                state = _SandboxLeaseState(
                    binding_id=context.sandbox_binding_id,
                    tenant_id=context.tenant_id,
                )
                self._states[context.sandbox_binding_id] = state
            elif state.tenant_id != context.tenant_id:
                raise WorkspaceViolation("sandbox binding cannot cross tenant boundaries")
            state.active_count += 1
        state.lock.acquire()
        try:
            if state.session is None:
                spec = self.spec_factory(context)
                if (
                    spec.context.sandbox_binding_id != context.sandbox_binding_id
                    or spec.context.tenant_id != context.tenant_id
                ):
                    raise WorkspaceViolation("sandbox acquire spec does not match task context")
                session = self.provider.acquire(spec)
                if session.binding_id != context.sandbox_binding_id:
                    try:
                        self.provider.release(session)
                    finally:
                        raise WorkspaceViolation("sandbox provider returned the wrong binding")
                state.session = session
                state.mounts = SandboxMountTable(
                    user_data_root=session.user_data_root,
                    skills_root=session.skills_root,
                )
            state.last_used = time.monotonic()
            return SandboxLease(manager=self, state=state, context=context)
        except Exception:
            state.lock.release()
            with self._registry_lock:
                state.active_count -= 1
                if state.active_count == 0 and state.session is None:
                    self._states.pop(state.binding_id, None)
            raise

    def release_idle(self, *, now: float | None = None) -> int:
        cutoff_now = time.monotonic() if now is None else float(now)
        evicted: list[SandboxSession] = []
        with self._registry_lock:
            for binding_id, state in list(self._states.items()):
                if (
                    state.active_count == 0
                    and state.session is not None
                    and cutoff_now - state.last_used >= self.idle_ttl_seconds
                ):
                    evicted.append(state.session)
                    state.session = None
                    state.mounts = None
                    self._states.pop(binding_id, None)
        for session in evicted:
            try:
                self.provider.release(session)
            except Exception:
                pass
        return len(evicted)

    def close(self) -> None:
        with self._registry_lock:
            if self._closed:
                return
            self._closed = True
        self._stop.set()
        if self._reaper is not None and self._reaper is not threading.current_thread():
            self._reaper.join(timeout=2)
        sessions: list[SandboxSession] = []
        with self._registry_lock:
            for state in self._states.values():
                if state.active_count == 0 and state.session is not None:
                    sessions.append(state.session)
            self._states.clear()
        for session in sessions:
            try:
                self.provider.release(session)
            except Exception:
                pass

    def _return_lease(self, state: _SandboxLeaseState) -> None:
        state.last_used = time.monotonic()
        with self._registry_lock:
            state.active_count -= 1
            if state.active_count < 0:
                state.active_count = 0
        state.lock.release()

    def _reap_loop(self, interval: float) -> None:
        while not self._stop.wait(interval):
            self.release_idle()

    @staticmethod
    def _validate_context(context: SandboxExecutionContext) -> None:
        if not context.task_id or not context.sandbox_binding_id or not context.tenant_id:
            raise WorkspaceViolation("sandbox execution context is incomplete")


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
