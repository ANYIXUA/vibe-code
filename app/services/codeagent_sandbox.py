from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Protocol, runtime_checkable

from app.services.codeagent_sandbox_paths import (
    SandboxMountTable,
    SandboxResolvedPath,
    SandboxWorkspaceDeadlineExceeded,
)
from app.services.codeagent_workspace import WorkspaceViolation


logger = logging.getLogger(__name__)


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
    output_limit_exceeded: bool = False

    @property
    def succeeded(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.output_limit_exceeded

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
    deadline_monotonic: float | None = None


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
    line_start: int = 1
    line_end: int = 0
    next_line_start: int | None = None
    line_truncated: bool = False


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
        *,
        line_start: int = 1,
        max_lines: int | None = None,
        deadline_monotonic: float | None = None,
    ) -> SandboxFileRead: ...

    def write_file(
        self,
        session: SandboxSession,
        path: SandboxResolvedPath,
        content: bytes,
        *,
        deadline_monotonic: float | None = None,
    ) -> SandboxFileWrite: ...

    def release(self, session: SandboxSession) -> None: ...


class SandboxAcquireError(RuntimeError):
    """A provider could not establish the requested task-tree session."""


class SandboxDeadlineExhausted(SandboxAcquireError):
    """The outer MCP call no longer has enough time for safe cleanup."""


class SandboxSessionError(RuntimeError):
    """A provider failure invalidated the current cached sandbox session."""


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
SandboxDeadlineSpecFactory = Callable[
    [SandboxExecutionContext, float],
    SandboxAcquireSpec,
]


@dataclass
class _SandboxLeaseState:
    binding_id: str
    tenant_id: str
    lock: threading.RLock = field(default_factory=threading.RLock)
    session: SandboxSession | None = None
    mounts: SandboxMountTable | None = None
    active_count: int = 0
    last_used: float = field(default_factory=time.monotonic)
    releasing: bool = False
    poisoned: bool = False
    close_when_idle: bool = False


class SandboxLease:
    """A serialized, provider-neutral view of one task-tree sandbox."""

    def __init__(
        self,
        *,
        manager: "SandboxLeaseManager",
        state: _SandboxLeaseState,
        context: SandboxExecutionContext,
        deadline_monotonic: float | None,
    ) -> None:
        self._manager = manager
        self._state = state
        self.context = context
        self.deadline_monotonic = deadline_monotonic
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
        try:
            return self._manager.provider.execute(self.session, command)
        except SandboxSessionError:
            self._manager._poison(self._state)
            raise

    def read_file(
        self,
        path: str | Path,
        *,
        max_bytes: int,
        line_start: int = 1,
        max_lines: int | None = None,
    ) -> SandboxFileRead:
        resolved = self.mounts.resolve(path, must_exist=True)
        if line_start == 1 and max_lines is None:
            try:
                if self.deadline_monotonic is None:
                    return self._manager.provider.read_file(self.session, resolved, max_bytes)
                return self._manager.provider.read_file(
                    self.session,
                    resolved,
                    max_bytes,
                    deadline_monotonic=self.deadline_monotonic,
                )
            except SandboxSessionError:
                self._manager._poison(self._state)
                raise
        try:
            return self._manager.provider.read_file(
                self.session,
                resolved,
                max_bytes,
                line_start=line_start,
                max_lines=max_lines,
                deadline_monotonic=self.deadline_monotonic,
            )
        except SandboxSessionError:
            self._manager._poison(self._state)
            raise

    def write_file(self, path: str | Path, content: bytes) -> SandboxFileWrite:
        resolved = self.mounts.resolve(path, for_write=True, must_exist=False)
        try:
            if self.deadline_monotonic is None:
                return self._manager.provider.write_file(self.session, resolved, bytes(content))
            return self._manager.provider.write_file(
                self.session,
                resolved,
                bytes(content),
                deadline_monotonic=self.deadline_monotonic,
            )
        except SandboxSessionError:
            self._manager._poison(self._state)
            raise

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
        deadline_spec_factory: SandboxDeadlineSpecFactory | None = None,
        idle_ttl_seconds: float,
        start_reaper: bool = True,
        reap_interval_seconds: float | None = None,
        close_wait_seconds: float = 2.0,
    ) -> None:
        if idle_ttl_seconds <= 0:
            raise ValueError("sandbox idle TTL must be positive")
        if close_wait_seconds < 0:
            raise ValueError("sandbox close wait must not be negative")
        self.provider = provider
        self.spec_factory = spec_factory
        self.deadline_spec_factory = deadline_spec_factory
        self.idle_ttl_seconds = float(idle_ttl_seconds)
        self._states: dict[str, _SandboxLeaseState] = {}
        self._registry_lock = threading.RLock()
        self._condition = threading.Condition(self._registry_lock)
        self._close_wait_seconds = float(close_wait_seconds)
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

    def acquire(
        self,
        context: SandboxExecutionContext,
        *,
        deadline_monotonic: float | None = None,
    ) -> SandboxLease:
        self._validate_context(context)
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            raise SandboxDeadlineExhausted("sandbox MCP deadline expired before acquire")
        with self._condition:
            while True:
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
                if state.releasing:
                    self._condition.wait()
                    continue
                state.active_count += 1
                break
        state.lock.acquire()
        try:
            if state.poisoned:
                poisoned_session = state.session
                state.session = None
                state.mounts = None
                state.poisoned = False
                if poisoned_session is not None:
                    self._release_session(poisoned_session)
            if state.session is None:
                try:
                    if (
                        deadline_monotonic is not None
                        and self.deadline_spec_factory is not None
                    ):
                        spec = self.deadline_spec_factory(context, deadline_monotonic)
                    else:
                        spec = self.spec_factory(context)
                except SandboxWorkspaceDeadlineExceeded as exc:
                    raise SandboxDeadlineExhausted(str(exc)) from exc
                if deadline_monotonic is not None:
                    if time.monotonic() >= deadline_monotonic:
                        raise SandboxDeadlineExhausted(
                            "sandbox MCP deadline expired while preparing the workspace"
                        )
                    spec = replace(spec, deadline_monotonic=deadline_monotonic)
                if (
                    spec.context.sandbox_binding_id != context.sandbox_binding_id
                    or spec.context.tenant_id != context.tenant_id
                ):
                    raise WorkspaceViolation("sandbox acquire spec does not match task context")
                try:
                    session = self.provider.acquire(spec)
                except SandboxDeadlineExhausted:
                    raise
                except Exception as exc:
                    raise SandboxAcquireError(
                        f"sandbox provider acquire failed: {exc}"
                    ) from exc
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
            return SandboxLease(
                manager=self,
                state=state,
                context=context,
                deadline_monotonic=deadline_monotonic,
            )
        except Exception:
            state.lock.release()
            with self._condition:
                state.active_count -= 1
                if (
                    state.active_count == 0
                    and state.session is None
                    and not state.releasing
                ):
                    self._states.pop(state.binding_id, None)
                self._condition.notify_all()
            raise

    def release_idle(self, *, now: float | None = None) -> int:
        cutoff_now = time.monotonic() if now is None else float(now)
        evicted: list[_SandboxLeaseState] = []
        with self._condition:
            for state in list(self._states.values()):
                if (
                    state.active_count == 0
                    and state.session is not None
                    and not state.releasing
                    and cutoff_now - state.last_used >= self.idle_ttl_seconds
                ):
                    state.releasing = True
                    evicted.append(state)
        for state in evicted:
            self._release_marked_state(state, remove=True)
        return len(evicted)

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            for state in self._states.values():
                state.close_when_idle = True
        self._stop.set()
        if self._reaper is not None and self._reaper is not threading.current_thread():
            self._reaper.join(timeout=2)
        idle_states: list[_SandboxLeaseState] = []
        with self._condition:
            for state in self._states.values():
                if state.active_count == 0 and not state.releasing:
                    state.releasing = True
                    idle_states.append(state)
        for state in idle_states:
            self._release_marked_state(state, remove=True)

        deadline = time.monotonic() + self._close_wait_seconds
        with self._condition:
            while any(
                state.active_count > 0 or state.releasing
                for state in self._states.values()
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(timeout=remaining)

    def _release_session(self, session: SandboxSession) -> None:
        try:
            self.provider.release(session)
        except Exception:
            logger.warning(
                "sandbox_release_failed provider=%s binding=%s session=%s",
                session.provider,
                session.binding_id,
                session.session_id,
                exc_info=True,
            )

    def _return_lease(self, state: _SandboxLeaseState) -> None:
        state.last_used = time.monotonic()
        release_on_return = False
        with self._condition:
            state.active_count -= 1
            if state.active_count < 0:
                state.active_count = 0
            if (
                state.active_count == 0
                and (state.poisoned or state.close_when_idle)
                and not state.releasing
            ):
                state.releasing = True
                release_on_return = True
            self._condition.notify_all()
        state.lock.release()
        if release_on_return:
            self._release_marked_state(state, remove=state.close_when_idle)

    def _poison(self, state: _SandboxLeaseState) -> None:
        with self._condition:
            state.poisoned = True

    def _release_marked_state(
        self,
        state: _SandboxLeaseState,
        *,
        remove: bool,
    ) -> None:
        state.lock.acquire()
        try:
            session = state.session
            state.session = None
            state.mounts = None
            state.poisoned = False
        finally:
            state.lock.release()
        if session is not None:
            self._release_session(session)
        with self._condition:
            state.releasing = False
            if remove or state.close_when_idle:
                if self._states.get(state.binding_id) is state:
                    self._states.pop(state.binding_id, None)
            self._condition.notify_all()

    def _reap_loop(self, interval: float) -> None:
        while not self._stop.wait(interval):
            self.release_idle()

    @staticmethod
    def _validate_context(context: SandboxExecutionContext) -> None:
        if not context.task_id or not context.sandbox_binding_id or not context.tenant_id:
            raise WorkspaceViolation("sandbox execution context is incomplete")
