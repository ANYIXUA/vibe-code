from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.services.codeagent_workspace import WorkspaceBoundary, WorkspaceViolation


def _workspace(tmp_path: Path) -> tuple[Path, WorkspaceBoundary]:
    root = tmp_path / "Repo"
    root.mkdir()
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root, WorkspaceBoundary(root)


def _link_directory(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except OSError as symlink_error:
        if sys.platform != "win32":
            pytest.skip(f"Symlink creation is unavailable: {symlink_error}")
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        check=False,
        capture_output=True,
        text=True,
        shell=False,
    )
    if completed.returncode != 0:
        pytest.skip(f"Junction creation is unavailable: {completed.stderr or completed.stdout}")


def test_workspace_resolves_normal_relative_file_and_future_leaf(tmp_path: Path) -> None:
    root, boundary = _workspace(tmp_path)

    assert boundary.resolve("src/main.py", must_exist=True) == (root / "src" / "main.py").resolve()
    assert boundary.resolve("src/future.py", must_exist=False) == (root / "src" / "future.py").resolve()


@pytest.mark.parametrize(
    "candidate",
    [
        "../outside.py",
        "src/../../outside.py",
        r"C:\Windows\system32\drivers\etc\hosts",
        r"\\server\share\secret.txt",
        "/etc/passwd",
        "src\x00secret.py",
        "src/main.py:alternate-stream",
        ".env.",
        "CON",
    ],
)
def test_workspace_rejects_absolute_parent_unc_drive_and_nul_paths(
    tmp_path: Path,
    candidate: str,
) -> None:
    _, boundary = _workspace(tmp_path)

    with pytest.raises(WorkspaceViolation):
        boundary.resolve(candidate, must_exist=False)


def test_workspace_rejects_case_variant_sibling_prefix_escape(tmp_path: Path) -> None:
    _, boundary = _workspace(tmp_path)
    sibling = tmp_path / "REPO-escape"
    sibling.mkdir()
    (sibling / "secret.txt").write_text("outside", encoding="utf-8")

    with pytest.raises(WorkspaceViolation):
        boundary.resolve("../REPO-escape/secret.txt", must_exist=True)


def test_workspace_rejects_symlink_or_junction_to_outside(tmp_path: Path) -> None:
    root, boundary = _workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")
    link = root / "linked"
    _link_directory(outside, link)

    with pytest.raises(WorkspaceViolation):
        boundary.resolve("linked/secret.txt", must_exist=True)


def test_workspace_rejects_symlink_or_junction_as_root(tmp_path: Path) -> None:
    actual = tmp_path / "actual"
    actual.mkdir()
    linked_root = tmp_path / "linked-root"
    _link_directory(actual, linked_root)

    with pytest.raises(WorkspaceViolation, match="root cannot be"):
        WorkspaceBoundary(linked_root)


def test_workspace_revalidates_after_parent_is_replaced_to_block_toctou(tmp_path: Path) -> None:
    root, boundary = _workspace(tmp_path)
    safe_dir = root / "mutable"
    safe_dir.mkdir()
    (safe_dir / "value.txt").write_text("safe", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "value.txt").write_text("outside", encoding="utf-8")

    assert boundary.resolve("mutable/value.txt", must_exist=True).read_text(encoding="utf-8") == "safe"
    shutil.rmtree(safe_dir)
    _link_directory(outside, safe_dir)

    with pytest.raises(WorkspaceViolation):
        boundary.resolve("mutable/value.txt", must_exist=True)


def test_workspace_secure_replace_updates_existing_file_without_leaving_boundary(
    tmp_path: Path,
) -> None:
    root, boundary = _workspace(tmp_path)

    result = boundary.replace_text(
        "src/main.py",
        old_text="VALUE = 1",
        new_text="VALUE = 2",
        max_bytes=1024,
    )

    assert result.changed is True
    assert result.relative_path == "src/main.py"
    assert (root / "src" / "main.py").read_text(encoding="utf-8") == "VALUE = 2\n"


def test_isolated_worktree_requirement_rejects_normal_clone_and_root_secrets(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()

    with pytest.raises(WorkspaceViolation, match="linked git worktree"):
        WorkspaceBoundary(root).require_isolated_worktree()

    (root / ".git").rmdir()
    metadata = tmp_path / "metadata" / "worktrees" / "task-1"
    metadata.mkdir(parents=True)
    (root / ".git").write_text(f"gitdir: {metadata}\n", encoding="utf-8")
    (root / ".env").write_text("TOKEN=secret\n", encoding="utf-8")

    with pytest.raises(WorkspaceViolation, match="sensitive root entry"):
        WorkspaceBoundary(root).require_isolated_worktree()


def test_isolated_worktree_requirement_accepts_clean_linked_worktree(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    metadata = tmp_path / "metadata" / "worktrees" / "task-1"
    metadata.mkdir(parents=True)
    (root / ".git").write_text(f"gitdir: {metadata}\n", encoding="utf-8")

    WorkspaceBoundary(root).require_isolated_worktree()
