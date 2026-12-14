from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app.services.codeagent_workspace import WorkspaceBoundary, WorkspaceViolation


_BINDING_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WINDOWS_DRIVE_PATTERN = re.compile(r"^[A-Za-z]:")
USER_DATA_ROOT = PurePosixPath("/mnt/user-data")
_SKILLS_ROOT = PurePosixPath("/mnt/skills")
_NUMERIC_USER_PATTERN = re.compile(r"^(0|[1-9][0-9]*):(0|[1-9][0-9]*)$")
_EXCLUDED_SNAPSHOT_NAMES = {
    ".codeagent-sandboxes",
    ".codeagent-attachments",
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    ".worktrees",
    "__pycache__",
    "artifacts",
    "build",
    "dist",
    "env",
    "htmlcov",
    "node_modules",
    "venv",
}


class SandboxWorkspaceDeadlineExceeded(WorkspaceViolation):
    """保留必要清理时间后，工作区准备已无足够执行预算。"""


# 校验容器用户采用非 root 的数字 UID:GID 格式。
def parse_numeric_sandbox_user(value: str) -> tuple[int, int]:
    match = _NUMERIC_USER_PATTERN.fullmatch(str(value).strip())
    if match is None:
        raise ValueError("Docker sandbox user must use numeric UID:GID form")
    uid, gid = int(match.group(1)), int(match.group(2))
    if uid == 0 or gid == 0:
        raise ValueError("Docker sandbox user must use a non-root numeric UID:GID")
    return uid, gid


@dataclass(frozen=True)
class SandboxMount:
    virtual_root: PurePosixPath
    host_root: Path
    writable: bool
    boundary: WorkspaceBoundary


@dataclass(frozen=True)
class SandboxResolvedPath:
    virtual_path: PurePosixPath
    host_path: Path
    writable: bool
    mount: SandboxMount


def sandbox_virtual_path(path: str | Path) -> PurePosixPath:
    """按沙箱挂载规则确定虚拟文件身份，恢复历史时无需访问宿主文件。"""
    raw = os.fspath(path)
    if not raw or "\x00" in raw:
        raise WorkspaceViolation("sandbox path is empty or contains NUL")
    if raw.startswith(("\\\\", "//")) or _WINDOWS_DRIVE_PATTERN.match(raw):
        raise WorkspaceViolation("sandbox path cannot use a host path")
    virtual = USER_DATA_ROOT / raw.replace("\\", "/")
    if ".." in virtual.parts:
        raise WorkspaceViolation("sandbox path cannot contain parent traversal")
    if not (virtual.is_relative_to(USER_DATA_ROOT) or virtual.is_relative_to(_SKILLS_ROOT)):
        raise WorkspaceViolation("sandbox path is outside the virtual mount table")
    return virtual


def git_diff_uses_literal_path(path: PurePosixPath) -> bool:
    """Git 在 -- 后仍将前导冒号和通配符解释为路径模式。"""
    if not path.is_relative_to(USER_DATA_ROOT):
        return False
    relative = path.relative_to(USER_DATA_ROOT).as_posix()
    return not relative.startswith(":") and not any(char in relative for char in "*?[")


class SandboxMountTable:
    """通过统一的规范路径策略解析两个公开沙盒根目录。"""

    # 建立可写用户数据根和只读技能根的两项虚拟挂载。
    def __init__(self, *, user_data_root: str | Path, skills_root: str | Path) -> None:
        self._mounts = (
            self._mount(USER_DATA_ROOT, user_data_root, writable=True),
            self._mount(_SKILLS_ROOT, skills_root, writable=False),
        )

    # 将宿主目录规范化为工作区边界，再绑定到虚拟根路径。
    @staticmethod
    def _mount(virtual_root: PurePosixPath, host_root: str | Path, *, writable: bool) -> SandboxMount:
        boundary = WorkspaceBoundary(host_root)
        return SandboxMount(
            virtual_root=virtual_root,
            host_root=boundary.root,
            writable=writable,
            boundary=boundary,
        )

    # 返回已配置的虚拟挂载及其读写权限。
    @property
    def mounts(self) -> tuple[SandboxMount, ...]:
        return self._mounts

    # 拒绝宿主路径、父级穿越和敏感文件，将允许的虚拟路径解析到挂载内。
    def resolve(
        self,
        path: str | Path,
        *,
        for_write: bool = False,
        must_exist: bool = True,
    ) -> SandboxResolvedPath:
        virtual = sandbox_virtual_path(path)
        mount = next(candidate for candidate in self._mounts if virtual.is_relative_to(candidate.virtual_root))
        if for_write and not mount.writable:
            raise WorkspaceViolation("sandbox mount is read only")

        relative = virtual.relative_to(mount.virtual_root).as_posix()
        if mount.boundary.is_sensitive(relative):
            raise WorkspaceViolation("sensitive sandbox path is not accessible")
        # 虚拟路径匹配后再校验宿主真实路径，阻止通过链接或联接逃出挂载根。
        host_path = mount.boundary.resolve(relative, must_exist=must_exist)
        return SandboxResolvedPath(
            virtual_path=virtual,
            host_path=host_path,
            writable=mount.writable,
            mount=mount,
        )


Runner = Callable[..., subprocess.CompletedProcess[str]]


class SandboxWorkspaceAllocator:
    """为单个沙盒绑定创建并复用具有 Git 基线的安全项目快照。"""

    MARKER_NAME = ".codeagent-sandbox-binding"

    # 校验快照源、资源池与可选所有者，准备串行分配工作区的锁。
    def __init__(
        self,
        *,
        source_root: str | Path,
        pool_root: str | Path,
        runner: Runner = subprocess.run,
        owner_uid: int | None = None,
        owner_gid: int | None = None,
    ) -> None:
        if (owner_uid is None) != (owner_gid is None):
            raise ValueError("sandbox workspace owner requires both UID and GID")
        if owner_uid is not None and (owner_uid < 0 or owner_gid is None or owner_gid < 0):
            raise ValueError("sandbox workspace UID and GID must not be negative")
        self.source = WorkspaceBoundary(source_root)
        self.pool_root = Path(pool_root).expanduser().resolve(strict=False)
        if self.pool_root == self.source.root:
            raise WorkspaceViolation("sandbox workspace pool cannot be the source root")
        self.pool_root.mkdir(parents=True, exist_ok=True)
        if not self.pool_root.is_dir():
            raise WorkspaceViolation("sandbox workspace pool must be a directory")
        self.runner = runner
        self.owner_uid = owner_uid
        self.owner_gid = owner_gid
        self._lock = threading.RLock()

    # 按绑定复用已验证快照，或分阶段复制并建立 Git 基线后发布工作区。
    def acquire(
        self,
        binding_id: str,
        *,
        deadline_monotonic: float | None = None,
        cleanup_margin_seconds: float = 15.0,
    ) -> Path:
        normalized = str(binding_id).strip()
        if not _BINDING_PATTERN.fullmatch(normalized):
            raise WorkspaceViolation("sandbox binding id is invalid")
        workspace = self.pool_root / hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
        with self._lock:
            self._require_deadline(deadline_monotonic, cleanup_margin_seconds)
            if workspace.exists():
                self._validate_existing(workspace, normalized)
                self._provision_owner(
                    workspace,
                    deadline_monotonic=deadline_monotonic,
                    cleanup_margin_seconds=cleanup_margin_seconds,
                )
                return workspace
            staging = self.pool_root / f".{workspace.name}.{uuid.uuid4().hex}.tmp"
            try:
                # 先复制到同一资源池下的临时目录，未完成的快照不会被其他调用复用。
                shutil.copytree(
                    self.source.root,
                    staging,
                    ignore=lambda directory, names: self._deadline_snapshot_ignore(
                        directory,
                        names,
                        deadline_monotonic=deadline_monotonic,
                        cleanup_margin_seconds=cleanup_margin_seconds,
                    ),
                    copy_function=lambda source, destination: self._deadline_copy_file(
                        source,
                        destination,
                        deadline_monotonic=deadline_monotonic,
                        cleanup_margin_seconds=cleanup_margin_seconds,
                    ),
                )
                self._require_deadline(deadline_monotonic, cleanup_margin_seconds)
                (staging / self.MARKER_NAME).write_text(normalized, encoding="utf-8")
                self._initialize_git_baseline(
                    staging,
                    deadline_monotonic=deadline_monotonic,
                    cleanup_margin_seconds=cleanup_margin_seconds,
                )
                self._provision_owner(
                    staging,
                    deadline_monotonic=deadline_monotonic,
                    cleanup_margin_seconds=cleanup_margin_seconds,
                )
                try:
                    # Git 基线和所有者准备完成后，再原子发布可复用的工作区。
                    os.replace(staging, workspace)
                except OSError:
                    if not workspace.exists():
                        raise
                    self._validate_existing(workspace, normalized)
                    shutil.rmtree(staging)
                return workspace
            except Exception:
                # 任一准备步骤失败都清理临时快照，保留已存在且通过验证的正式工作区。
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
                raise

    # 排除敏感文件、链接、缓存和工作区池，避免快照包含越界内容。
    def _snapshot_ignore(self, directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        directory_path = Path(directory)
        for name in names:
            child = directory_path / name
            try:
                source_relative = child.relative_to(self.source.root)
            except ValueError as exc:
                raise WorkspaceViolation("snapshot traversal escaped the source root") from exc
            if (
                name in _EXCLUDED_SNAPSHOT_NAMES
                or name == self.pool_root.name
                or self.source.is_sensitive(source_relative)
                or child.is_symlink()
                or self._is_junction(child)
            ):
                ignored.add(name)
        return ignored

    # 先检查复制预算，再计算当前目录应跳过的快照条目。
    def _deadline_snapshot_ignore(
        self,
        directory: str,
        names: list[str],
        *,
        deadline_monotonic: float | None,
        cleanup_margin_seconds: float,
    ) -> set[str]:
        self._require_deadline(deadline_monotonic, cleanup_margin_seconds)
        return self._snapshot_ignore(directory, names)

    # 分块复制文件并反复检查截止时间，为失败清理保留预算。
    def _deadline_copy_file(
        self,
        source: str,
        destination: str,
        *,
        deadline_monotonic: float | None,
        cleanup_margin_seconds: float,
    ) -> str:
        self._require_deadline(deadline_monotonic, cleanup_margin_seconds)
        source_path = Path(source)
        destination_path = Path(destination)
        with source_path.open("rb") as reader, destination_path.open("wb") as writer:
            while True:
                self._require_deadline(deadline_monotonic, cleanup_margin_seconds)
                chunk = reader.read(1024 * 1024)
                if not chunk:
                    break
                writer.write(chunk)
        self._require_deadline(deadline_monotonic, cleanup_margin_seconds)
        shutil.copystat(source_path, destination_path, follow_symlinks=False)
        self._require_deadline(deadline_monotonic, cleanup_margin_seconds)
        return str(destination_path)

    # 初始化快照仓库并提交基线，排除内部绑定标记文件。
    def _initialize_git_baseline(
        self,
        workspace: Path,
        *,
        deadline_monotonic: float | None,
        cleanup_margin_seconds: float,
    ) -> None:
        self._run_git(
            workspace,
            ["init", "--quiet"],
            deadline_monotonic=deadline_monotonic,
            cleanup_margin_seconds=cleanup_margin_seconds,
        )
        exclude = workspace / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(f"{self.MARKER_NAME}\n", encoding="utf-8")
        self._run_git(
            workspace,
            ["add", "--all", "--", "."],
            deadline_monotonic=deadline_monotonic,
            cleanup_margin_seconds=cleanup_margin_seconds,
        )
        self._run_git(
            workspace,
            [
                "-c",
                "user.name=CodeAgent Sandbox",
                "-c",
                "user.email=sandbox@example.invalid",
                "commit",
                "--quiet",
                "--allow-empty",
                "-m",
                "sandbox baseline",
            ],
            deadline_monotonic=deadline_monotonic,
            cleanup_margin_seconds=cleanup_margin_seconds,
        )

    # 禁用 Git 钩子并限制命令超时，将预算耗尽统一映射为准备超时。
    def _run_git(
        self,
        workspace: Path,
        arguments: list[str],
        *,
        deadline_monotonic: float | None,
        cleanup_margin_seconds: float,
    ) -> None:
        try:
            self.runner(
                ["git", "-c", "core.hooksPath=/dev/null", *arguments],
                cwd=str(workspace),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                shell=False,
                timeout=self._deadline_timeout(
                    deadline_monotonic,
                    cleanup_margin_seconds,
                    maximum=60.0,
                ),
            )
        except subprocess.TimeoutExpired as exc:
            raise SandboxWorkspaceDeadlineExceeded(
                "sandbox MCP deadline expired while creating the workspace baseline"
            ) from exc

    # 检查剩余预算是否足以保留清理时间，否则停止准备工作区。
    @staticmethod
    def _require_deadline(
        deadline_monotonic: float | None,
        cleanup_margin_seconds: float,
    ) -> None:
        if cleanup_margin_seconds < 0:
            raise ValueError("sandbox cleanup margin must not be negative")
        if (
            deadline_monotonic is not None
            and deadline_monotonic - time.monotonic() <= cleanup_margin_seconds
        ):
            raise SandboxWorkspaceDeadlineExceeded(
                "sandbox MCP deadline has no remaining workspace cleanup budget"
            )

    # 从剩余总预算扣除清理余量，计算当前步骤允许的最长时间。
    @classmethod
    def _deadline_timeout(
        cls,
        deadline_monotonic: float | None,
        cleanup_margin_seconds: float,
        *,
        maximum: float,
    ) -> float:
        cls._require_deadline(deadline_monotonic, cleanup_margin_seconds)
        if deadline_monotonic is None:
            return maximum
        return min(
            maximum,
            max(0.1, deadline_monotonic - time.monotonic() - cleanup_margin_seconds),
        )

    # 拒绝链接和异常目录，并校验快照绑定标记与请求一致。
    def _validate_existing(self, workspace: Path, binding_id: str) -> None:
        if workspace.is_symlink() or self._is_junction(workspace) or not workspace.is_dir():
            raise WorkspaceViolation("sandbox workspace is not a safe directory")
        marker = workspace / self.MARKER_NAME
        try:
            recorded = marker.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise WorkspaceViolation("sandbox binding marker is missing or unreadable") from exc
        if recorded != binding_id:
            raise WorkspaceViolation("sandbox binding marker does not match the workspace")

    # 在 POSIX 主机上递归设置快照所有者，供容器指定 UID:GID 使用。
    def _provision_owner(
        self,
        workspace: Path,
        *,
        deadline_monotonic: float | None,
        cleanup_margin_seconds: float,
    ) -> None:
        if os.name != "posix" or self.owner_uid is None or self.owner_gid is None:
            return

        # 检查单个条目无符号链接，并在剩余预算内调整其所有者。
        def apply(path: Path) -> None:
            self._require_deadline(deadline_monotonic, cleanup_margin_seconds)
            if path.is_symlink():
                raise WorkspaceViolation("sandbox workspace cannot contain symlinks")
            current = os.stat(path, follow_symlinks=False)
            if current.st_uid == self.owner_uid and current.st_gid == self.owner_gid:
                return
            try:
                os.chown(
                    path,
                    self.owner_uid,
                    self.owner_gid,
                    follow_symlinks=False,
                )
            except OSError as exc:
                raise WorkspaceViolation(
                    "sandbox workspace ownership could not be provisioned for the container UID:GID"
                ) from exc
            self._require_deadline(deadline_monotonic, cleanup_margin_seconds)

        self._require_deadline(deadline_monotonic, cleanup_margin_seconds)
        for directory, directory_names, file_names in os.walk(
            workspace,
            topdown=False,
            followlinks=False,
        ):
            root = Path(directory)
            for name in file_names:
                apply(root / name)
            for name in directory_names:
                apply(root / name)
        apply(workspace)

    # 在平台支持时识别目录联接，供工作区边界检查使用。
    @staticmethod
    def _is_junction(path: Path) -> bool:
        checker = getattr(os.path, "isjunction", None)
        return bool(checker(path)) if checker is not None else False
