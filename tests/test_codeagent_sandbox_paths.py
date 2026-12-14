from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from app.services.codeagent_sandbox_paths import (
    SandboxMountTable,
    SandboxWorkspaceDeadlineExceeded,
    SandboxWorkspaceAllocator,
    git_diff_uses_literal_path,
    parse_numeric_sandbox_user,
    sandbox_virtual_path,
)
from app.services.codeagent_workspace import WorkspaceViolation


def _mount_table(tmp_path: Path) -> SandboxMountTable:
    user_data = tmp_path / "user-data"
    skills = tmp_path / "skills"
    (user_data / "app").mkdir(parents=True)
    skills.mkdir()
    (user_data / "app" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    (user_data / ".env").write_text("SECRET=value\n", encoding="utf-8")
    (skills / "SKILL.md").write_text("# Approved skill\n", encoding="utf-8")
    return SandboxMountTable(user_data_root=user_data, skills_root=skills)


def test_relative_paths_normalize_to_user_data_virtual_root(tmp_path: Path) -> None:
    table = _mount_table(tmp_path)

    resolved = table.resolve("app/main.py")

    assert resolved.virtual_path.as_posix() == "/mnt/user-data/app/main.py"
    assert resolved.host_path == tmp_path / "user-data" / "app" / "main.py"
    assert resolved.writable is True


def test_virtual_path_matches_mounts_and_preserves_directory_boundaries(tmp_path: Path) -> None:
    table = _mount_table(tmp_path)
    path = sandbox_virtual_path(r".\app\main.py")
    assert path == table.resolve("/mnt/user-data/app/main.py").virtual_path
    assert path.is_relative_to(sandbox_virtual_path("app"))
    assert not sandbox_virtual_path("app2/main.py").is_relative_to(sandbox_virtual_path("app"))
    assert path != sandbox_virtual_path("/mnt/skills/app/main.py")
    assert path != sandbox_virtual_path("App/main.py")


@pytest.mark.parametrize("path", ["", "../a", "C:/a", "//server/share", "/mnt/user-data2/a", "a\x00b"])
def test_virtual_path_rejects_invalid_sandbox_paths(path: str) -> None:
    with pytest.raises(WorkspaceViolation):
        sandbox_virtual_path(path)


@pytest.mark.parametrize("path", [".", "app", "/mnt/user-data/app/main.py"])
def test_literal_git_paths_use_the_selected_tree(path: str) -> None:
    assert git_diff_uses_literal_path(sandbox_virtual_path(path))


@pytest.mark.parametrize("path", ["app/*.py", "a?.py", "a[12].py", ":(glob)app/**", ":!app"])
def test_git_pathspec_patterns_require_workspace_scope(path: str) -> None:
    assert not git_diff_uses_literal_path(sandbox_virtual_path(path))


def test_skills_are_readable_but_never_writable(tmp_path: Path) -> None:
    table = _mount_table(tmp_path)

    readable = table.resolve("/mnt/skills/SKILL.md")

    assert readable.host_path.read_text(encoding="utf-8") == "# Approved skill\n"
    assert readable.writable is False
    with pytest.raises(WorkspaceViolation, match="read only"):
        table.resolve("/mnt/skills/SKILL.md", for_write=True)


@pytest.mark.parametrize(
    "unsafe",
    [
        "../outside.txt",
        "/mnt/user-data/../skills/SKILL.md",
        "/etc/passwd",
        "C:/Windows/System32/drivers/etc/hosts",
        "\\\\server\\share\\secret.txt",
        "app/NUL.txt",
        "app/trailing. ",
        "app/bad\x00name",
    ],
)
def test_mount_table_rejects_paths_outside_canonical_roots(
    tmp_path: Path,
    unsafe: str,
) -> None:
    table = _mount_table(tmp_path)

    with pytest.raises(WorkspaceViolation):
        table.resolve(unsafe, must_exist=False)


def test_mount_table_rejects_sensitive_files(tmp_path: Path) -> None:
    table = _mount_table(tmp_path)

    with pytest.raises(WorkspaceViolation, match="sensitive"):
        table.resolve("/mnt/user-data/.env")


def test_mount_table_rejects_symlink_crossing(tmp_path: Path) -> None:
    table = _mount_table(tmp_path)
    link = tmp_path / "user-data" / "linked"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is not available on this Windows profile")

    with pytest.raises(WorkspaceViolation, match="symlink|junction"):
        table.resolve("linked/secret.txt")


def _source_repository(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    (source / "app").mkdir(parents=True)
    (source / "config" / "secrets").mkdir(parents=True)
    (source / "nested").mkdir(parents=True)
    (source / "node_modules" / "package").mkdir(parents=True)
    (source / ".worktrees" / "nested").mkdir(parents=True)
    (source / ".codeagent-sandboxes" / "nested").mkdir(parents=True)
    (source / "app" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / ".env").write_text("SECRET=value\n", encoding="utf-8")
    (source / "config" / "secrets" / "token.txt").write_text(
        "NESTED_SECRET_TOKEN\n",
        encoding="utf-8",
    )
    (source / "nested" / ".npmrc").write_text(
        "//registry.example.invalid/:_authToken=NPM_SECRET\n",
        encoding="utf-8",
    )
    (source / "nested" / "id_rsa").write_text(
        "PRIVATE_KEY_MATERIAL\n",
        encoding="utf-8",
    )
    (source / "node_modules" / "package" / "index.js").write_text(
        "module.exports = 1\n",
        encoding="utf-8",
    )
    (source / ".worktrees" / "nested" / "copy.txt").write_text("skip", encoding="utf-8")
    (source / ".codeagent-sandboxes" / "nested" / "copy.txt").write_text(
        "skip",
        encoding="utf-8",
    )
    return source


def test_workspace_allocator_reuses_binding_and_isolates_other_bindings(
    tmp_path: Path,
) -> None:
    source = _source_repository(tmp_path)
    allocator = SandboxWorkspaceAllocator(
        source_root=source,
        pool_root=tmp_path / "pool",
    )

    first = allocator.acquire("binding-a")
    same = allocator.acquire("binding-a")
    other = allocator.acquire("binding-b")

    assert first == same
    assert first != other
    assert (first / "app" / "main.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert not (first / ".env").exists()
    assert not (first / "config" / "secrets").exists()
    assert not (first / "nested" / ".npmrc").exists()
    assert not (first / "nested" / "id_rsa").exists()
    assert not (first / "node_modules").exists()
    assert not (first / ".worktrees").exists()
    assert not (first / ".codeagent-sandboxes").exists()
    (first / "app" / "main.py").write_text("VALUE = 2\n", encoding="utf-8")
    assert (other / "app" / "main.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    diff = subprocess.run(
        ["git", "diff", "--", "app/main.py"],
        cwd=first,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "-VALUE = 1" in diff.stdout
    assert "+VALUE = 2" in diff.stdout


def test_workspace_snapshot_execution_cannot_observe_nested_secrets(tmp_path: Path) -> None:
    source = _source_repository(tmp_path)
    allocator = SandboxWorkspaceAllocator(
        source_root=source,
        pool_root=tmp_path / "pool",
    )

    workspace = allocator.acquire("binding-a")
    completed = subprocess.run(
        [
            "python",
            "-c",
            (
                "from pathlib import Path; "
                "targets=[Path('config/secrets/token.txt'),Path('nested/.npmrc'),Path('nested/id_rsa')]; "
                "print('|'.join('present' if p.exists() else 'absent' for p in targets))"
            ),
        ],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=True,
    )

    assert completed.stdout.strip() == "absent|absent|absent"
    assert "NESTED_SECRET_TOKEN" not in completed.stdout


def test_workspace_allocator_rejects_binding_marker_collision(tmp_path: Path) -> None:
    source = _source_repository(tmp_path)
    pool = tmp_path / "pool"
    allocator = SandboxWorkspaceAllocator(source_root=source, pool_root=pool)
    workspace = allocator.acquire("binding-a")
    (workspace / ".codeagent-sandbox-binding").write_text("other-binding", encoding="utf-8")

    with pytest.raises(WorkspaceViolation, match="binding marker"):
        allocator.acquire("binding-a")


def test_workspace_allocator_does_not_start_when_cleanup_budget_is_exhausted(
    tmp_path: Path,
) -> None:
    source = _source_repository(tmp_path)
    pool = tmp_path / "pool"
    allocator = SandboxWorkspaceAllocator(source_root=source, pool_root=pool)

    with pytest.raises(SandboxWorkspaceDeadlineExceeded, match="cleanup budget"):
        allocator.acquire(
            "binding-a",
            deadline_monotonic=time.monotonic() + 10,
            cleanup_margin_seconds=15,
        )

    assert list(pool.iterdir()) == []


def test_workspace_allocator_checks_deadline_between_large_file_chunks(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "large.bin").write_bytes(b"x" * (3 * 1024 * 1024))
    pool = tmp_path / "pool"
    allocator = SandboxWorkspaceAllocator(source_root=source, pool_root=pool)
    checks = 0

    def expire_during_copy(_deadline, _margin):
        nonlocal checks
        checks += 1
        if checks >= 7:
            raise SandboxWorkspaceDeadlineExceeded("copy deadline exhausted")

    monkeypatch.setattr(allocator, "_require_deadline", expire_during_copy)

    with pytest.raises(SandboxWorkspaceDeadlineExceeded, match="copy deadline"):
        allocator.acquire("binding-a", deadline_monotonic=100, cleanup_margin_seconds=0)

    assert checks >= 7
    assert list(pool.iterdir()) == []


def test_numeric_sandbox_user_is_required_for_host_workspace_ownership() -> None:
    assert parse_numeric_sandbox_user("65532:65531") == (65532, 65531)
    with pytest.raises(ValueError, match="numeric UID:GID"):
        parse_numeric_sandbox_user("sandbox:sandbox")
    with pytest.raises(ValueError, match="non-root"):
        parse_numeric_sandbox_user("0:65532")
    with pytest.raises(ValueError, match="non-root"):
        parse_numeric_sandbox_user("65532:0")


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership is not available")
def test_workspace_allocator_provisions_configured_posix_owner(tmp_path: Path) -> None:
    source = _source_repository(tmp_path)
    expected_uid = 65532 if os.getuid() == 0 else os.getuid()
    expected_gid = 65532 if os.getgid() == 0 else os.getgid()
    allocator = SandboxWorkspaceAllocator(
        source_root=source,
        pool_root=tmp_path / "pool",
        owner_uid=expected_uid,
        owner_gid=expected_gid,
    )

    workspace = allocator.acquire("binding-a")

    assert workspace.stat().st_uid == expected_uid
    assert workspace.stat().st_gid == expected_gid
    assert (workspace / "app" / "main.py").stat().st_uid == expected_uid
