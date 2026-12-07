"""Batch archive extraction into sibling directories, independent of Git/model services."""
from __future__ import annotations

from dataclasses import dataclass, field
import lzma
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import tempfile
from typing import Callable
import zipfile
import zlib

from app.services.codeagent_workspace import WorkspaceBoundary, WorkspaceViolation


MAX_MEMBERS = 10_000
MAX_EXPANDED_BYTES = 10 * 1024**3
_ARCHIVE_SUFFIXES = (".zip", ".rar", ".7z", ".tar", ".tgz", ".tar.gz", ".tar.bz2", ".tar.xz", ".gz", ".bz2", ".xz")


class ArchiveFailure(ValueError):
    pass


@dataclass(frozen=True)
class ExtractionItem:
    archive: str
    status: str
    destination: str | None = None
    reason: str = ""
    files: int = 0
    bytes_written: int = 0


@dataclass
class ExtractionResult:
    root: Path
    items: list[ExtractionItem] = field(default_factory=list)
    exit_code: int = 0

    @property
    def report(self) -> str:
        lines = [f"解压目录：{self.root}"]
        labels = {"extracted": "成功", "skipped": "跳过", "failed": "失败", "unsupported": "不支持", "cancelled": "中断"}
        for item in self.items:
            detail = f" → {item.destination}" if item.destination else ""
            detail += f"；{item.reason}" if item.reason else f"；{item.files} 个文件，{item.bytes_written} 字节"
            lines.append(f"{labels[item.status]}：{item.archive}{detail}")
        if not self.items:
            lines.append("当前目录没有压缩包。")
        else:
            counts = {status: sum(item.status == status for item in self.items) for status in labels}
            lines.append(f"汇总：成功 {counts['extracted']}，跳过 {counts['skipped']}，"
                         f"失败 {counts['failed']}，不支持 {counts['unsupported']}，中断 {counts['cancelled']}")
        if self.exit_code == 130:
            lines.append("已停止；此前成功解压的内容和所有原压缩包均已保留，后续包未处理。")
        return "\n".join(lines)


def _member_path(info: zipfile.ZipInfo, boundary: WorkspaceBoundary) -> Path:
    name = info.filename.replace("\\", "/")
    parts = name.rstrip("/").split("/")
    if (not name or "\x00" in name or name.startswith("/")
            or any(part in {"", ".", ".."} for part in parts)):
        raise ArchiveFailure("压缩包包含不安全路径。")
    mode = info.external_attr >> 16
    kind = stat.S_IFMT(mode)
    if kind not in {0, stat.S_IFREG, stat.S_IFDIR} or kind == stat.S_IFDIR and not info.is_dir():
        raise ArchiveFailure("压缩包包含链接或特殊文件。")
    if info.flag_bits & 1:
        raise ArchiveFailure("暂不支持加密 ZIP。")
    return boundary.resolve(str(PurePosixPath(*parts)), must_exist=False)


def _unpack_zip(source, staging: Path, *, max_members: int, max_bytes: int) -> tuple[int, int]:
    boundary = WorkspaceBoundary(staging)
    with zipfile.ZipFile(source) as archive:
        members = archive.infolist()
        if len(members) > max_members:
            raise ArchiveFailure(f"单个压缩包超过 {max_members} 个条目。")
        if sum(info.file_size for info in members) > max_bytes:
            raise ArchiveFailure(f"单个压缩包的展开大小超过 {max_bytes} 字节。")
        targets = []
        names = set()
        for info in members:
            target = _member_path(info, boundary)
            key = target.relative_to(staging).as_posix().casefold()
            if key in names:
                raise ArchiveFailure("压缩包存在重名或大小写冲突的条目。")
            names.add(key)
            targets.append((info, target))
        count = total = 0
        for info, target in targets:
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            # Never use extractall: paths and object types were checked above.
            boundary.resolve(target.relative_to(staging), must_exist=False)
            with archive.open(info) as reader, target.open("xb") as writer:
                written = 0
                while chunk := reader.read(1024 * 1024):
                    written += len(chunk)
                    total += len(chunk)
                    if total > max_bytes or written > info.file_size:
                        raise ArchiveFailure("实际展开大小超过限制。")
                    writer.write(chunk)
                if written != info.file_size:
                    raise ArchiveFailure("压缩包条目大小与实际内容不一致。")
            count += 1
        return count, total


def _identity(path: Path) -> tuple[int, int]:
    value = path.lstat()
    return value.st_dev, value.st_ino


def _publish(staging: Path, destination: Path) -> None:
    if os.name == "nt":
        # Windows rename fails if any destination object already exists.
        os.rename(staging, destination)
        return
    # POSIX rename may replace an empty directory. Reserve the name exclusively
    # first; a concurrent writer making it nonempty makes the rename fail.
    destination.mkdir()
    reservation = _identity(destination)
    try:
        os.rename(staging, destination)
    except BaseException:
        if destination.exists() and _identity(destination) == reservation:
            try:
                destination.rmdir()
            except OSError:
                pass
        raise


def _extract_one(root: WorkspaceBoundary, source: Path, *, max_members: int, max_bytes: int) -> ExtractionItem:
    destination = root.root / source.stem
    if source.stem.casefold() == ".git" or source.stem.startswith(".codeagent-extract-"):
        raise ArchiveFailure("解压目标名称保留给仓库或临时元数据。")
    if os.path.lexists(destination):
        return ExtractionItem(source.name, "skipped", destination.name, "目标已经存在，未覆盖。")
    destination = root.resolve(source.stem, must_exist=False)
    selected = root.resolve(source.name)
    original = selected.lstat()
    if not stat.S_ISREG(original.st_mode):
        raise ArchiveFailure("压缩包必须是普通文件。")
    descriptor = os.open(selected, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    staging = None
    staged_identity = None
    files = written = 0
    try:
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino) != (original.st_dev, original.st_ino):
                raise ArchiveFailure("压缩包在打开时发生变化。")
            staging = Path(tempfile.mkdtemp(prefix=".codeagent-extract-", dir=root.root))
            staged_identity = _identity(staging)
            files, written = _unpack_zip(stream, staging, max_members=max_members, max_bytes=max_bytes)
            final = os.fstat(stream.fileno())
            if (final.st_size, final.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns):
                raise ArchiveFailure("压缩包在解压期间发生变化。")
        root.resolve(source.name)
        root.resolve(destination.name, must_exist=False)
        try:
            _publish(staging, destination)
        except FileExistsError:
            return ExtractionItem(source.name, "skipped", destination.name, "目标已被其他操作创建，未覆盖。")
        return ExtractionItem(source.name, "extracted", destination.name, files=files, bytes_written=written)
    except KeyboardInterrupt:
        # Preserve an already published archive even if interruption lands
        # immediately after rename but before its receipt is returned.
        if os.path.lexists(destination) and _identity(destination) == staged_identity:
            error = KeyboardInterrupt()
            error.completed_item = ExtractionItem(source.name, "extracted", destination.name, files=files, bytes_written=written)
            raise error
        raise
    finally:
        if staging is not None and staging.exists():
            # Delete only the generated directory with the identity we created.
            checked = root.resolve(staging.name)
            if checked.parent == root.root and _identity(checked) == staged_identity:
                shutil.rmtree(checked)


def extract_archives(directory: Path, *, max_members: int = MAX_MEMBERS,
                     max_bytes: int = MAX_EXPANDED_BYTES,
                     progress: Callable[[str], None] | None = None) -> ExtractionResult:
    if max_members < 1 or max_bytes < 1:
        raise ValueError("解压数量和大小限制必须为正数。")
    boundary = WorkspaceBoundary(directory)
    result = ExtractionResult(boundary.root)
    archives = sorted((path for path in boundary.root.iterdir()
                       if path.name.lower().endswith(_ARCHIVE_SUFFIXES) and not path.is_dir()),
                      key=lambda path: path.name.casefold())
    try:
        for source in archives:
            if progress:
                progress(f"正在处理：{source.name}")
            if source.suffix.lower() != ".zip":
                result.items.append(ExtractionItem(source.name, "unsupported", reason="目前支持 ZIP，原文件未改动。"))
                result.exit_code = 1
                continue
            try:
                item = _extract_one(boundary, source, max_members=max_members, max_bytes=max_bytes)
            except (ArchiveFailure, WorkspaceViolation) as exc:
                item = ExtractionItem(source.name, "failed", reason=str(exc))
            except (zipfile.BadZipFile, EOFError, zlib.error, lzma.LZMAError):
                item = ExtractionItem(source.name, "failed", reason="ZIP 已损坏或格式无效。")
            except NotImplementedError:
                item = ExtractionItem(source.name, "failed", reason="当前 Python 不支持包内压缩算法。")
            except (OSError, RuntimeError, ValueError) as exc:
                item = ExtractionItem(source.name, "failed", reason=f"无法完成解压（{type(exc).__name__}）。")
            result.items.append(item)
            if item.status == "failed":
                result.exit_code = 1
    except KeyboardInterrupt as exc:
        completed = getattr(exc, "completed_item", None)
        result.items.append(completed or ExtractionItem(source.name, "cancelled", reason="本包尚未发布，临时内容已清理。"))
        result.exit_code = 130
    return result
