from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path


SENSITIVE_PATH_PARTS = {".git", ".ssh", ".aws", ".azure", ".kube", ".codeagent-attachments", "secrets"}
SENSITIVE_FILE_NAMES = {
    ".codeagent-sandbox-binding",
    ".env",
    ".env.local",
    ".env.production",
    ".npmrc",
    ".pypirc",
    "credentials",
    "id_dsa",
    "id_ed25519",
    "id_rsa",
    "known_hosts",
}
WINDOWS_RESERVED_NAMES = {
    "AUX",
    "CLOCK$",
    "CON",
    "NUL",
    "PRN",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


class WorkspaceViolation(ValueError):
    """请求的路径或操作越过了规范化工作区边界。"""


class WorkspaceEditConflict(WorkspaceViolation):
    """请求的确定性文本替换无法安全应用。"""


@dataclass(frozen=True)
class WorkspaceEditResult:
    relative_path: str
    changed: bool
    before_sha256: str
    after_sha256: str
    bytes_written: int


@dataclass(frozen=True)
class WorkspaceReadResult:
    content: bytes
    original_bytes: int
    sha256: str
    truncated: bool
    line_start: int = 1
    line_end: int = 0
    next_line_start: int | None = None
    line_truncated: bool = False


# 在平台提供检测接口时识别目录联接。
def _is_junction(path: Path) -> bool:
    checker = getattr(os.path, "isjunction", None)
    return bool(checker(path)) if checker is not None else False


# 提取设备号和文件节点号，供打开前后的文件身份比较。
def _identity(stat_result: os.stat_result) -> tuple[int, int]:
    return int(stat_result.st_dev), int(stat_result.st_ino)


class WorkspaceBoundary:
    """通过规范路径与文件校验解析、打开仓库文件，不依赖字符串前缀判断归属。"""

    # 拒绝链接根目录，并记录实际存在的规范化工作区根路径。
    def __init__(self, root: str | Path) -> None:
        configured_root = Path(root).expanduser()
        if configured_root.is_symlink() or _is_junction(configured_root):
            raise WorkspaceViolation("workspace root cannot be a symlink or junction")
        try:
            canonical_root = configured_root.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceViolation("workspace root must exist") from exc
        if not canonical_root.is_dir():
            raise WorkspaceViolation("workspace root must be a directory")
        self.root = canonical_root
        self._root_key = self._path_key(canonical_root)

    # 校验相对路径、设备名和每级链接，确认规范化目标仍在工作区内。
    def resolve(self, path: str | Path, *, must_exist: bool = True) -> Path:
        raw = os.fspath(path)
        if not raw or "\x00" in raw:
            raise WorkspaceViolation("workspace path is empty or contains NUL")
        candidate_path = Path(raw)
        if candidate_path.is_absolute() or candidate_path.drive or raw.startswith(("//", "\\\\")):
            raise WorkspaceViolation("workspace path must be relative")
        if any(part == ".." for part in candidate_path.parts):
            raise WorkspaceViolation("workspace path cannot contain parent traversal")
        for part in candidate_path.parts:
            if ":" in part or part.endswith((" ", ".")):
                raise WorkspaceViolation("workspace path contains an unsafe platform-specific name")
            reserved_stem = part.split(".", 1)[0].upper()
            if reserved_stem in WINDOWS_RESERVED_NAMES:
                raise WorkspaceViolation("workspace path contains a reserved device name")

        lexical = self.root.joinpath(candidate_path)
        # 规范化前后均检查链接或联接，既校验请求路径，也校验解析后的目标路径。
        self._reject_reparse_points(lexical)
        try:
            resolved = lexical.resolve(strict=must_exist)
        except OSError as exc:
            raise WorkspaceViolation("workspace path does not exist") from exc
        self._ensure_within_root(resolved)
        self._reject_reparse_points(resolved)
        if must_exist and not resolved.exists():
            raise WorkspaceViolation("workspace path does not exist")
        return resolved

    # 先确认目标属于工作区，再生成统一的相对路径表示。
    def relative_path(self, path: str | Path) -> str:
        candidate = Path(path).resolve(strict=False)
        self._ensure_within_root(candidate)
        return candidate.relative_to(self.root).as_posix()

    # 识别凭据目录、密钥和真实环境文件，保留示例配置可访问。
    def is_sensitive(self, path: str | Path) -> bool:
        raw_parts = [part.casefold() for part in Path(os.fspath(path)).parts]
        if any(part in SENSITIVE_PATH_PARTS for part in raw_parts):
            return True
        if not raw_parts:
            return False
        name = raw_parts[-1]
        return name in SENSITIVE_FILE_NAMES or (
            name.startswith(".env.") and name not in {".env.example", ".env.production.example"}
        )

    # 验证工作区是有效的关联 Git worktree，并拒绝根目录中的敏感条目。
    def require_isolated_worktree(self) -> None:
        """启用模型控制的修改前，要求使用有效且根目录无敏感条目的关联 worktree。"""

        marker = self.root / ".git"
        if marker.is_symlink() or _is_junction(marker) or not marker.is_file():
            raise WorkspaceViolation("sandbox workspace must be a linked git worktree")
        try:
            marker_text = marker.read_text(encoding="utf-8", errors="strict")
        except (OSError, UnicodeError) as exc:
            raise WorkspaceViolation("linked git worktree marker is unreadable") from exc
        prefix, separator, target = marker_text.strip().partition(":")
        if separator != ":" or prefix.casefold() != "gitdir" or not target.strip():
            raise WorkspaceViolation("sandbox workspace must be a linked git worktree")
        metadata = Path(target.strip())
        if not metadata.is_absolute():
            metadata = marker.parent / metadata
        try:
            metadata = metadata.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceViolation("linked git worktree metadata does not exist") from exc
        if not metadata.is_dir() or metadata.is_symlink() or _is_junction(metadata):
            raise WorkspaceViolation("linked git worktree metadata is unsafe")

        sensitive_entries = sorted(
            child.name
            for child in self.root.iterdir()
            if child.name != ".git" and self.is_sensitive(child.name)
        )
        if sensitive_entries:
            raise WorkspaceViolation(
                "sandbox workspace contains sensitive root entry: "
                + ", ".join(sensitive_entries)
            )

    # 安全打开非敏感文件并校验身份，在字节上限内读取 UTF-8 文本。
    def read_text(self, path: str | Path, *, max_bytes: int) -> str:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        resolved = self.resolve(path, must_exist=True)
        relative = self.relative_path(resolved)
        if self.is_sensitive(relative):
            raise WorkspaceViolation("sensitive workspace path is not readable")
        if not resolved.is_file():
            raise WorkspaceViolation("workspace path must be a file")

        before = os.stat(resolved, follow_symlinks=False)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(resolved, flags)
        except OSError as exc:
            raise WorkspaceViolation("workspace file could not be opened safely") from exc
        try:
            # 比较已打开文件与预检对象的身份，减少检查到打开之间的路径替换风险。
            if _identity(os.fstat(descriptor)) != _identity(before):
                raise WorkspaceViolation("workspace file changed while opening")
            if self.resolve(relative, must_exist=True) != resolved:
                raise WorkspaceViolation("workspace path changed while opening")
            payload = self._read_descriptor(descriptor, max_bytes=max_bytes)
        finally:
            os.close(descriptor)
        return payload.decode("utf-8", errors="replace")

    # 流式计算全文件长度和哈希，仅保留受预算限制的头部内容。
    def read_bytes_head(self, path: str | Path, *, max_bytes: int) -> WorkspaceReadResult:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        resolved = self.resolve(path, must_exist=True)
        relative = self.relative_path(resolved)
        if self.is_sensitive(relative):
            raise WorkspaceViolation("sensitive workspace path is not readable")
        if not resolved.is_file():
            raise WorkspaceViolation("workspace path must be a file")

        before = os.stat(resolved, follow_symlinks=False)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(resolved, flags)
        except OSError as exc:
            raise WorkspaceViolation("workspace file could not be opened safely") from exc
        digest = hashlib.sha256()
        head = bytearray()
        total = 0
        try:
            if _identity(os.fstat(descriptor)) != _identity(before):
                raise WorkspaceViolation("workspace file changed while opening")
            while True:
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
                if len(head) < max_bytes:
                    head.extend(chunk[: max_bytes - len(head)])
            if self.resolve(relative, must_exist=True) != resolved:
                raise WorkspaceViolation("workspace path changed while reading")
        finally:
            os.close(descriptor)
        return WorkspaceReadResult(
            content=bytes(head),
            original_bytes=total,
            sha256=digest.hexdigest(),
            truncated=total > max_bytes,
        )

    # 流式扫描指定行窗口并计算完整文件哈希，限制所选内容占用的内存。
    def read_bytes_window(
        self,
        path: str | Path,
        *,
        line_start: int,
        max_lines: int,
        max_bytes: int,
    ) -> WorkspaceReadResult:
        """读取受限的行窗口，同时计算完整文件的哈希。

        扫描时不保留请求起始行之前的字节，并将超长目标行限制在 ``max_bytes`` 内。
        超长行被截断后，续读位置推进到下一行，避免按行读取的调用方反复请求
        无法用行号表示的行内字节偏移。
        """

        if line_start < 1 or max_lines < 1 or max_bytes < 1:
            raise ValueError("read window bounds must be positive")
        resolved = self.resolve(path, must_exist=True)
        relative = self.relative_path(resolved)
        if self.is_sensitive(relative):
            raise WorkspaceViolation("sensitive workspace path is not readable")
        if not resolved.is_file():
            raise WorkspaceViolation("workspace path must be a file")

        before = os.stat(resolved, follow_symlinks=False)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(resolved, flags)
        except OSError as exc:
            raise WorkspaceViolation("workspace file could not be opened safely") from exc

        digest = hashlib.sha256()
        selected: list[bytes] = []
        current = bytearray()
        current_line = 1
        current_overflow = False
        selected_line_truncated = False
        selection_done = False
        continuation_line: int | None = None
        used = 0
        total = 0
        total_lines = 0
        last_byte: int | None = None

        # 仅为目标行收集受字节上限限制的数据片段，记录单行溢出。
        def collect(segment: bytes) -> None:
            nonlocal current_overflow
            if (
                selection_done
                or current_line < line_start
                or len(selected) >= max_lines
                or current_overflow
            ):
                return
            remaining = max_bytes + 1 - len(current)
            accepted = segment[: max(0, remaining)]
            current.extend(accepted)
            if len(accepted) < len(segment):
                current_overflow = True

        # 完成当前行的预算判断和收集，计算下一次应继续读取的行号。
        def finish_line() -> None:
            nonlocal current_line, current, current_overflow, used
            nonlocal selected_line_truncated, selection_done, continuation_line
            if (
                not selection_done
                and current_line >= line_start
                and len(selected) < max_lines
            ):
                payload = bytes(current).removesuffix(b"\r")
                separator_bytes = 1 if selected else 0
                required = separator_bytes + len(payload)
                if not current_overflow and used + required <= max_bytes:
                    selected.append(payload)
                    used += required
                    if len(selected) >= max_lines:
                        selection_done = True
                        continuation_line = current_line + 1
                elif not selected and (current_overflow or len(payload) > max_bytes):
                    selected.append(payload[:max_bytes])
                    used = len(selected[0])
                    selected_line_truncated = True
                    selection_done = True
                    continuation_line = current_line + 1
                else:
                    selection_done = True
                    continuation_line = current_line
            current_line += 1
            current = bytearray()
            current_overflow = False

        try:
            if _identity(os.fstat(descriptor)) != _identity(before):
                raise WorkspaceViolation("workspace file changed while opening")
            while True:
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
                last_byte = chunk[-1]
                cursor = 0
                while True:
                    newline = chunk.find(b"\n", cursor)
                    if newline < 0:
                        collect(chunk[cursor:])
                        break
                    collect(chunk[cursor:newline])
                    total_lines += 1
                    finish_line()
                    cursor = newline + 1
            if total > 0 and last_byte != ord("\n"):
                total_lines += 1
                finish_line()
            if self.resolve(relative, must_exist=True) != resolved:
                raise WorkspaceViolation("workspace path changed while reading")
        finally:
            os.close(descriptor)

        line_end = line_start + len(selected) - 1 if selected else line_start - 1
        if continuation_line is None and line_end < total_lines:
            continuation_line = line_end + 1
        if (
            continuation_line is not None
            and continuation_line > total_lines
            and not selected_line_truncated
        ):
            continuation_line = None
        has_more = continuation_line is not None
        return WorkspaceReadResult(
            content=b"\n".join(selected),
            original_bytes=total,
            sha256=digest.hexdigest(),
            truncated=has_more,
            line_start=line_start,
            line_end=line_end,
            next_line_start=continuation_line,
            line_truncated=selected_line_truncated,
        )

    # 安全创建同目录临时文件，持久化后原子替换目标并返回前后哈希。
    def write_bytes_atomic(self, path: str | Path, content: bytes) -> WorkspaceEditResult:
        resolved = self.resolve(path, must_exist=False)
        relative = self.relative_path(resolved)
        if self.is_sensitive(relative):
            raise WorkspaceViolation("sensitive workspace path is not writable")
        parent = self.resolve(Path(relative).parent or ".", must_exist=True)
        if not parent.is_dir():
            raise WorkspaceViolation("workspace parent path must be a directory")
        before_payload = b""
        if resolved.exists():
            before_payload = self.read_bytes_head(relative, max_bytes=max(1, resolved.stat().st_size)).content
        temporary = parent / f".{resolved.name}.{os.getpid()}.{id(content)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = -1
        try:
            descriptor = os.open(temporary, flags, 0o600)
            view = memoryview(bytes(content))
            while view:
                written = os.write(descriptor, view[:65536])
                view = view[written:]
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = -1
            self._reject_reparse_points(temporary)
            # 同目录临时文件写入并同步后再替换，避免目标暴露未写完的内容。
            os.replace(temporary, resolved)
        except Exception:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        encoded = bytes(content)
        return WorkspaceEditResult(
            relative_path=relative,
            changed=before_payload != encoded,
            before_sha256=hashlib.sha256(before_payload).hexdigest(),
            after_sha256=hashlib.sha256(encoded).hexdigest(),
            bytes_written=len(encoded),
        )

    # 在同一安全文件描述符上执行唯一文本替换，并在写入前复核文件身份。
    def replace_text(
        self,
        path: str | Path,
        *,
        old_text: str,
        new_text: str,
        max_bytes: int,
    ) -> WorkspaceEditResult:
        if not old_text:
            raise WorkspaceEditConflict("old_text must not be empty")
        resolved = self.resolve(path, must_exist=True)
        relative = self.relative_path(resolved)
        if self.is_sensitive(relative):
            raise WorkspaceViolation("sensitive workspace path is not writable")
        if not resolved.is_file():
            raise WorkspaceViolation("workspace path must be an existing file")

        before = os.stat(resolved, follow_symlinks=False)
        flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(resolved, flags)
        except OSError as exc:
            raise WorkspaceViolation("workspace file could not be opened safely") from exc
        try:
            if _identity(os.fstat(descriptor)) != _identity(before):
                raise WorkspaceViolation("workspace file changed while opening")
            payload = self._read_descriptor(descriptor, max_bytes=max_bytes)
            source = payload.decode("utf-8")
            occurrences = source.count(old_text)
            if occurrences != 1:
                raise WorkspaceEditConflict(
                    f"old_text must match exactly once; matched {occurrences} times"
                )
            updated = source.replace(old_text, new_text, 1)
            encoded = updated.encode("utf-8")
            if len(encoded) > max_bytes:
                raise WorkspaceEditConflict("patched file exceeds workspace byte limit")
            if self.resolve(relative, must_exist=True) != resolved:
                raise WorkspaceViolation("workspace path changed before write")
            if _identity(os.stat(resolved, follow_symlinks=False)) != _identity(before):
                raise WorkspaceViolation("workspace file changed before write")
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.write(descriptor, encoded)
            os.ftruncate(descriptor, len(encoded))
            os.fsync(descriptor)
        except UnicodeDecodeError as exc:
            raise WorkspaceEditConflict("workspace file must be UTF-8 text") from exc
        finally:
            os.close(descriptor)

        before_hash = hashlib.sha256(payload).hexdigest()
        after_hash = hashlib.sha256(encoded).hexdigest()
        return WorkspaceEditResult(
            relative_path=relative,
            changed=before_hash != after_hash,
            before_sha256=before_hash,
            after_sha256=after_hash,
            bytes_written=len(encoded),
        )

    # 逐级拒绝符号链接或目录联接，阻止路径穿过重解析点。
    def _reject_reparse_points(self, candidate: Path) -> None:
        try:
            relative = candidate.relative_to(self.root)
        except ValueError as exc:
            raise WorkspaceViolation("workspace path escaped the canonical root") from exc
        current = self.root
        for part in relative.parts:
            current = current / part
            if not os.path.lexists(current):
                break
            if current.is_symlink() or _is_junction(current):
                raise WorkspaceViolation("workspace path cannot cross symlinks or junctions")

    # 比较规范化公共路径，拒绝跨盘或逃出工作区根的目标。
    def _ensure_within_root(self, candidate: Path) -> None:
        candidate_key = self._path_key(candidate)
        try:
            common = os.path.commonpath([self._root_key, candidate_key])
        except ValueError as exc:
            raise WorkspaceViolation("workspace path is on another drive") from exc
        if common != self._root_key:
            raise WorkspaceViolation("workspace path escaped the canonical root")

    # 生成适合当前平台路径比较的绝对路径键。
    @staticmethod
    def _path_key(path: Path) -> str:
        return os.path.normcase(os.path.abspath(os.fspath(path)))

    # 从描述符起点读取至多上限加一字节，超限时明确拒绝。
    @staticmethod
    def _read_descriptor(descriptor: int, *, max_bytes: int) -> bytes:
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        os.lseek(descriptor, 0, os.SEEK_SET)
        while remaining > 0:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        payload = b"".join(chunks)
        if len(payload) > max_bytes:
            raise WorkspaceViolation("workspace file exceeds byte limit")
        return payload
