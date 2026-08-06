from __future__ import annotations

import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.services import codeagent_sandbox as sandbox


class LeaseProvider:
    name = "lease-test"

    def __init__(self) -> None:
        self.acquire_count = 0
        self.release_count = 0
        self.fail_acquire_count = 0
        self.fail_release = False
        self.fail_execute_once = False
        self.release_started: threading.Event | None = None
        self.allow_release: threading.Event | None = None
        self.storage: dict[str, dict[str, bytes]] = {}
        self.active_by_binding: dict[str, int] = {}
        self.max_active_by_binding: dict[str, int] = {}
        self.active_total = 0
        self.max_active_total = 0
        self.execute_barrier: threading.Barrier | None = None
        self._lock = threading.Lock()

    def acquire(self, spec):
        with self._lock:
            self.acquire_count += 1
            acquire_number = self.acquire_count
            if self.fail_acquire_count > 0:
                self.fail_acquire_count -= 1
                raise RuntimeError("temporary acquire failure")
        self.storage.setdefault(spec.context.sandbox_binding_id, {})
        return sandbox.SandboxSession(
            provider=self.name,
            session_id=f"session-{spec.context.sandbox_binding_id}-{acquire_number}",
            binding_id=spec.context.sandbox_binding_id,
            user_data_root=spec.user_data_root,
            skills_root=spec.skills_root,
        )

    def execute(self, session, command):
        if self.fail_execute_once:
            self.fail_execute_once = False
            raise sandbox.SandboxSessionError("session transport is unavailable")
        with self._lock:
            active = self.active_by_binding.get(session.binding_id, 0) + 1
            self.active_by_binding[session.binding_id] = active
            self.active_total += 1
            self.max_active_total = max(self.max_active_total, self.active_total)
            self.max_active_by_binding[session.binding_id] = max(
                active,
                self.max_active_by_binding.get(session.binding_id, 0),
            )
        if self.execute_barrier is not None:
            self.execute_barrier.wait(timeout=2)
        time.sleep(0.02)
        with self._lock:
            self.active_by_binding[session.binding_id] -= 1
            self.active_total -= 1
        return sandbox.SandboxResult(
            returncode=0,
            stdout="ok",
            stderr="",
            timed_out=False,
            output_truncated=False,
            output_sha256=hashlib.sha256(b"ok\n").hexdigest(),
            duration_ms=20,
            sandbox_policy={"provider": self.name},
        )

    def read_file(self, session, path, max_bytes):
        content = self.storage[session.binding_id][path.virtual_path.as_posix()]
        return sandbox.SandboxFileRead(
            content=content[:max_bytes],
            original_bytes=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            truncated=len(content) > max_bytes,
        )

    def write_file(self, session, path, content):
        payload = bytes(content)
        self.storage[session.binding_id][path.virtual_path.as_posix()] = payload
        path.host_path.parent.mkdir(parents=True, exist_ok=True)
        path.host_path.write_bytes(payload)
        return sandbox.SandboxFileWrite(
            bytes_written=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )

    def release(self, session):
        self.release_count += 1
        if self.release_started is not None:
            self.release_started.set()
        if self.allow_release is not None:
            self.allow_release.wait(timeout=2)
        if self.fail_release:
            raise RuntimeError("release failed")


def _context(task: str, binding: str, parent: str | None = None):
    return sandbox.SandboxExecutionContext(
        task_id=task,
        parent_task_id=parent,
        sandbox_binding_id=binding,
        tenant_id="tenant-a",
    )


def _manager(
    tmp_path: Path,
    provider: LeaseProvider,
    *,
    ttl: float = 300,
    close_wait: float = 2,
):
    roots: dict[str, tuple[Path, Path]] = {}

    def spec_factory(context):
        user_data, skills = roots.setdefault(
            context.sandbox_binding_id,
            (
                tmp_path / context.sandbox_binding_id / "user-data",
                tmp_path / context.sandbox_binding_id / "skills",
            ),
        )
        user_data.mkdir(parents=True, exist_ok=True)
        skills.mkdir(parents=True, exist_ok=True)
        return sandbox.SandboxAcquireSpec(
            context=context,
            user_data_root=user_data,
            skills_root=skills,
        )

    return sandbox.SandboxLeaseManager(
        provider=provider,
        spec_factory=spec_factory,
        idle_ttl_seconds=ttl,
        start_reaper=False,
        close_wait_seconds=close_wait,
    )


def test_manager_is_lazy_and_parent_child_reuse_one_binding(tmp_path: Path) -> None:
    provider = LeaseProvider()
    manager = _manager(tmp_path, provider)
    parent = _context("parent", "shared")
    child = _context("child", "shared", parent="parent")

    assert provider.acquire_count == 0
    with manager.acquire(parent) as lease:
        lease.write_file("/mnt/user-data/shared.txt", b"parent change")
    with manager.acquire(child) as lease:
        observed = lease.read_file("/mnt/user-data/shared.txt", max_bytes=100)

    assert observed.content == b"parent change"
    assert provider.acquire_count == 1
    manager.close()


def test_manager_passes_absolute_deadline_to_workspace_spec_factory(
    tmp_path: Path,
) -> None:
    provider = LeaseProvider()
    observed_deadlines: list[float] = []
    context = _context("task", "binding")

    def ordinary_factory(_context):
        raise AssertionError("ordinary factory must not prepare a deadline-bound workspace")

    def deadline_factory(execution_context, deadline_monotonic):
        observed_deadlines.append(deadline_monotonic)
        user_data = tmp_path / "user-data"
        skills = tmp_path / "skills"
        user_data.mkdir()
        skills.mkdir()
        return sandbox.SandboxAcquireSpec(
            context=execution_context,
            user_data_root=user_data,
            skills_root=skills,
        )

    manager = sandbox.SandboxLeaseManager(
        provider=provider,
        spec_factory=ordinary_factory,
        deadline_spec_factory=deadline_factory,
        idle_ttl_seconds=300,
        start_reaper=False,
    )
    deadline = time.monotonic() + 60

    try:
        with manager.acquire(context, deadline_monotonic=deadline):
            pass
    finally:
        manager.close()

    assert observed_deadlines == [deadline]


def test_manager_classifies_workspace_deadline_as_non_retryable(
    tmp_path: Path,
) -> None:
    provider = LeaseProvider()
    context = _context("task", "binding")

    def ordinary_factory(_context):
        raise AssertionError("ordinary factory must not be called")

    def deadline_factory(_context, _deadline_monotonic):
        raise sandbox.SandboxWorkspaceDeadlineExceeded("cleanup budget exhausted")

    manager = sandbox.SandboxLeaseManager(
        provider=provider,
        spec_factory=ordinary_factory,
        deadline_spec_factory=deadline_factory,
        idle_ttl_seconds=300,
        start_reaper=False,
    )

    try:
        with pytest.raises(sandbox.SandboxDeadlineExhausted, match="cleanup budget"):
            manager.acquire(context, deadline_monotonic=time.monotonic() + 60)
    finally:
        manager.close()

    assert provider.acquire_count == 0


def test_concurrent_first_acquire_creates_one_session_and_serializes_binding(
    tmp_path: Path,
) -> None:
    provider = LeaseProvider()
    manager = _manager(tmp_path, provider)
    context = _context("task", "shared")
    command = sandbox.SandboxCommand(
        argv=("python", "--version"),
        cwd=sandbox.PurePosixPath("/mnt/user-data"),
        timeout=5,
        env={},
    )

    def execute_once(_):
        with manager.acquire(context) as lease:
            return lease.execute(command).stdout

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(execute_once, range(8)))

    assert results == ["ok"] * 8
    assert provider.acquire_count == 1
    assert provider.max_active_by_binding["shared"] == 1
    manager.close()


def test_failed_acquire_is_not_cached(tmp_path: Path) -> None:
    provider = LeaseProvider()
    provider.fail_acquire_count = 1
    manager = _manager(tmp_path, provider)
    context = _context("task", "binding")

    with pytest.raises(RuntimeError, match="temporary acquire failure"):
        manager.acquire(context)
    with manager.acquire(context):
        pass

    assert provider.acquire_count == 2
    manager.close()


def test_different_bindings_execute_in_parallel_and_use_distinct_sessions(
    tmp_path: Path,
) -> None:
    provider = LeaseProvider()
    provider.execute_barrier = threading.Barrier(2)
    manager = _manager(tmp_path, provider)
    command = sandbox.SandboxCommand(
        argv=("python", "--version"),
        cwd=sandbox.PurePosixPath("/mnt/user-data"),
        timeout=5,
        env={},
    )

    def execute(context):
        with manager.acquire(context) as lease:
            return lease.session.session_id, lease.execute(command).stdout

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(execute, _context("task-a", "binding-a"))
        second = pool.submit(execute, _context("task-b", "binding-b"))
        results = [first.result(), second.result()]

    session_ids = {session_id for session_id, _ in results}
    assert len(session_ids) == 2
    assert any(value.startswith("session-binding-a-") for value in session_ids)
    assert any(value.startswith("session-binding-b-") for value in session_ids)
    assert provider.max_active_total == 2
    manager.close()


def test_idle_release_evicts_session_but_preserves_binding_storage(tmp_path: Path) -> None:
    provider = LeaseProvider()
    manager = _manager(tmp_path, provider, ttl=1)
    context = _context("task", "binding")
    with manager.acquire(context) as lease:
        lease.write_file("state.txt", b"persisted")

    released = manager.release_idle(now=time.monotonic() + 2)

    assert released == 1
    assert provider.release_count == 1
    with manager.acquire(context) as lease:
        assert lease.read_file("state.txt", max_bytes=100).content == b"persisted"
    assert provider.acquire_count == 2
    manager.close()


def test_release_failure_still_evicts_untrusted_session(
    tmp_path: Path,
    caplog,
) -> None:
    provider = LeaseProvider()
    provider.fail_release = True
    manager = _manager(tmp_path, provider, ttl=1)
    context = _context("task", "binding")
    with manager.acquire(context):
        pass

    assert manager.release_idle(now=time.monotonic() + 2) == 1
    assert "sandbox_release_failed" in caplog.text
    provider.fail_release = False
    with manager.acquire(context):
        pass

    assert provider.acquire_count == 2
    manager.close()


def test_idle_release_blocks_reacquire_until_old_session_is_gone(tmp_path: Path) -> None:
    provider = LeaseProvider()
    provider.release_started = threading.Event()
    provider.allow_release = threading.Event()
    manager = _manager(tmp_path, provider, ttl=1)
    context = _context("task", "binding")
    with manager.acquire(context):
        pass

    def reacquire_session_id() -> str:
        with manager.acquire(context) as lease:
            return lease.session.session_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        evicting = pool.submit(manager.release_idle, now=time.monotonic() + 2)
        assert provider.release_started.wait(timeout=1)
        reacquiring = pool.submit(reacquire_session_id)
        time.sleep(0.05)
        assert reacquiring.done() is False
        provider.allow_release.set()
        assert evicting.result(timeout=2) == 1
        session_id = reacquiring.result(timeout=2)

    assert session_id == "session-binding-2"
    manager.close()


def test_transport_failure_poisons_session_and_forces_reacquire(tmp_path: Path) -> None:
    provider = LeaseProvider()
    provider.fail_execute_once = True
    manager = _manager(tmp_path, provider)
    context = _context("task", "binding")
    command = sandbox.SandboxCommand(
        argv=("python", "--version"),
        cwd=sandbox.PurePosixPath("/mnt/user-data"),
        timeout=5,
        env={},
    )

    with pytest.raises(sandbox.SandboxSessionError, match="transport"):
        with manager.acquire(context) as lease:
            lease.execute(command)
    with manager.acquire(context) as recovered:
        assert recovered.session.session_id == "session-binding-2"

    assert provider.acquire_count == 2
    assert provider.release_count == 1
    manager.close()


def test_close_defers_active_session_release_until_lease_returns(tmp_path: Path) -> None:
    provider = LeaseProvider()
    manager = _manager(tmp_path, provider, close_wait=0.01)
    lease = manager.acquire(_context("task", "binding"))

    manager.close()

    assert provider.release_count == 0
    lease.close()
    assert provider.release_count == 1
    with pytest.raises(RuntimeError, match="closed"):
        manager.acquire(_context("other", "binding"))
