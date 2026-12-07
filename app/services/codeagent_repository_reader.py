"""Read bounded, versioned text from a task's server-selected repository snapshot."""

from __future__ import annotations

import codecs
import hashlib
import io
import json
import os
import re
import stat
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import regex

from app.services.codeagent_workspace import WorkspaceBoundary, WorkspaceViolation


MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_VIEW_BYTES = 16 * 1024
MAX_VIEW_LINES = 200
MAX_SCAN_FILES = 3000
MAX_MATCHES = 40
READ_TIMEOUT_SECONDS = 30
_PRIVATE_KEY_HEADER = re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")


class _Failure(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _check_time(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise _Failure("repository_read_timeout", "The repository read deadline was reached.")


def _positive(arguments: dict, key: str, default: int) -> int:
    value = arguments.get(key, default)
    if type(value) is not int or value <= 0:
        raise _Failure("MCP_INVALID_ARGUMENTS", f"{key} must be a positive integer.")
    return value


def _sensitive(boundary: WorkspaceBoundary, relative: Path) -> bool:
    # Apply file-name rules to ancestors too, including a directory named '.env'.
    return any(
        boundary.is_sensitive(part)
        or part.lower().endswith((".pem", ".key", ".p12", ".pfx", ".ppk"))
        or part.casefold() in {"id_ecdsa", "id_ecdsa_sk", "id_ed25519_sk", ".gnupg", ".netrc"}
        for part in relative.parts
    )


def _resolve(boundary: WorkspaceBoundary, path: object) -> tuple[Path, str]:
    if not isinstance(path, str) or not path or "\\" in path or any(ord(ch) < 32 for ch in path):
        raise _Failure("repository_path_invalid", "Use a relative repository path with forward slashes.")
    if _sensitive(boundary, Path(path)):
        raise _Failure("repository_sensitive_path", "This repository path is restricted.")
    # Validate the lexical path before querying the manifest or the filesystem.
    resolved = boundary.resolve(path, must_exist=False)
    return resolved, resolved.relative_to(boundary.root).as_posix()


def _path_issue(root: Path, relative: str) -> str | None:
    from app.services.codeagent_repository_snapshot import snapshot_path_issue

    return snapshot_path_issue(root, relative)


def _require_materialized(root: Path, relative: str) -> None:
    issue = _path_issue(root, relative)
    if issue:
        raise _Failure(issue, "This path references repository content outside the downloaded snapshot.")


def _signature(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _changed() -> _Failure:
    return _Failure("repository_file_changed", "The repository object changed. Read it again from the pinned snapshot.")


def _check_path(boundary: WorkspaceBoundary, relative: str, expected: tuple[int, ...]) -> None:
    try:
        current = boundary.resolve(relative).lstat()
    except (OSError, WorkspaceViolation) as exc:
        raise _changed() from exc
    if _signature(current) != expected:
        raise _changed()


def _unsafe_object(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


@dataclass(frozen=True)
class _TextInfo:
    sha256: str
    size: int
    lines: int


def _scan_text(
    boundary: WorkspaceBoundary, path: Path, relative: str, deadline: float,
    visit: Callable[[int, str], None],
) -> _TextInfo:
    before = path.lstat()
    if stat.S_ISDIR(before.st_mode):
        raise _Failure("repository_is_directory", "Select a file or list this directory.")
    if _unsafe_object(before) or not stat.S_ISREG(before.st_mode):
        raise _Failure("repository_path_invalid", "Only regular repository files are readable.")
    if before.st_size > MAX_FILE_BYTES:
        raise _Failure("repository_file_too_large", "The file exceeds the repository file size limit.")
    signature = _signature(before)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    digest = hashlib.sha256()
    total = number = 0
    decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8-sig")(), translate=True)
    pending: list[str] = []

    def finish_line(tail: str) -> None:
        nonlocal number
        line = "".join([*pending, tail]) if pending else tail
        pending.clear()
        number += 1
        if number % 256 == 0:
            _check_time(deadline)
        if "PRIVATE KEY-----" in line and _PRIVATE_KEY_HEADER.search(line):
            raise _Failure("repository_sensitive_path", "Private key material cannot be read.")
        visit(number, line)

    try:
        descriptor_signature = _signature(os.fstat(fd))
        # Windows reports different ctime semantics through lstat and fstat.
        # Compare change times only within the same API, both before and after the read.
        if descriptor_signature[:-1] != signature[:-1]:
            raise _changed()
        _check_path(boundary, relative, signature)
        while True:
            _check_time(deadline)
            chunk = os.read(fd, min(65536, MAX_FILE_BYTES + 1 - total))
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise _Failure("repository_file_too_large", "The file exceeds the repository file size limit.")
            if b"\x00" in chunk or re.search(rb"[\x01-\x08\x0e-\x1a\x1c-\x1f]", chunk):
                raise _Failure("repository_file_binary", "Only UTF-8 text files are supported.")
            digest.update(chunk)
            decoded = decoder.decode(chunk, final=not chunk)
            segments = decoded.split("\n")
            for segment in segments[:-1]:
                finish_line(segment)
            if segments[-1]:
                pending.append(segments[-1])
            if not chunk:
                break
        if pending:
            finish_line("")
        if total != before.st_size or _signature(os.fstat(fd)) != descriptor_signature:
            raise _changed()
        _check_path(boundary, relative, signature)
        _check_time(deadline)
    finally:
        os.close(fd)
    return _TextInfo(digest.hexdigest(), total, number)


def _redact(value: str) -> str:
    from app.services.codeagent_mcp_tools import redact_sensitive_data

    return redact_sensitive_data(value)


def _utf8_prefix(text: str, size: int) -> str:
    # The input was strictly decoded; only a code point crossing the display boundary can be incomplete.
    return text.encode("utf-8")[:size].decode("utf-8", errors="ignore")


def _view(
    boundary: WorkspaceBoundary, args: dict, deadline: float, *,
    require_materialized: bool = True, check_cancelled: Callable[[], None] | None = None,
) -> dict:
    start = _positive(args, "line_start", 1)
    end = _positive(args, "line_end", start + MAX_VIEW_LINES - 1)
    expected = args.get("expected_content_sha256")
    if end < start or ("expected_content_sha256" in args and
                       (not isinstance(expected, str) or not re.fullmatch("[a-fA-F0-9]{64}", expected))):
        raise _Failure("MCP_INVALID_ARGUMENTS", "Use an inclusive line range and a valid SHA-256 digest.")
    path, relative = _resolve(boundary, args.get("file_path"))
    if require_materialized:
        _require_materialized(boundary.root, relative)
    lines = []
    used = 0
    line_truncated = redacted = False
    reason = None

    def collect(number: int, line: str) -> None:
        nonlocal used, reason, line_truncated, redacted
        if check_cancelled is not None and number % 256 == 0:
            check_cancelled()
        if number < start or number > end or reason:
            return
        if len(lines) == MAX_VIEW_LINES:
            reason = "line_limit"
            return
        visible = _redact(line)
        line_redacted = visible != line
        # Account for both original and redacted bytes, including separators.
        cost = max(len(line.encode()), len(visible.encode())) + int(bool(lines))
        if used + cost > MAX_VIEW_BYTES:
            reason = "byte_limit"
            if lines:
                return
            line_truncated = True
            reason = "long_line_partial_no_byte_continuation"
            visible = _utf8_prefix(visible, MAX_VIEW_BYTES)
        redacted |= line_redacted
        lines.append({"line_number": number, "text": visible})
        used += cost

    info = _scan_text(boundary, path, relative, deadline, collect)
    if expected and info.sha256 != expected.lower():
        raise _changed()
    last = lines[-1]["line_number"] if lines else None
    has_more = last is not None and last < info.lines
    return {
        "summary": f"Read {len(lines)} lines from {relative}.",
        "file_path": relative, "lines": lines, "requested_line_start": start, "requested_line_end": end,
        "line_start": start if lines else None, "line_end": last,
        "has_more": has_more, "next_line_start": last + 1 if has_more else None,
        "eof": not has_more, "content_truncated": bool(reason), "line_truncated": line_truncated,
        "limit_reason": reason, "limit_code": reason,
        "content_sha256": info.sha256, "original_file_bytes": info.size, "redacted": redacted,
    }


def _entries(boundary: WorkspaceBoundary, path: Path, relative: str, deadline: float) -> tuple[list[dict], tuple]:
    before = path.lstat()
    if not stat.S_ISDIR(before.st_mode) or _unsafe_object(before):
        raise _Failure("repository_not_directory", "Select a repository directory.")
    signature = _signature(before)
    entries = []
    with os.scandir(path) as directory:
        for entry in directory:
            _check_time(deadline)
            child = Path(relative, entry.name)
            if _sensitive(boundary, child):
                continue
            if "\\" in entry.name or ":" in entry.name or any(ord(ch) < 32 for ch in entry.name):
                continue
            st = entry.stat(follow_symlinks=False)
            if _unsafe_object(st) or not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                continue
            entries.append({
                "name": entry.name, "path": child.as_posix(),
                "type": "directory" if stat.S_ISDIR(st.st_mode) else "file",
            })
    _check_path(boundary, relative, signature)
    entries.sort(key=lambda item: (item["type"] != "directory", item["name"]))
    return entries, signature


def _list(boundary: WorkspaceBoundary, args: dict, deadline: float, identity: dict) -> dict:
    limit = _positive(args, "limit", 100)
    if limit > 200:
        raise _Failure("MCP_INVALID_ARGUMENTS", "The directory limit cannot exceed 200.")
    path, relative = _resolve(boundary, args.get("path", "."))
    _require_materialized(boundary.root, relative)
    entries, signature = _entries(boundary, path, relative, deadline)
    material = json.dumps([identity, relative, signature, entries], separators=(",", ":"), sort_keys=True)
    fingerprint = hashlib.sha256(material.encode()).hexdigest()
    start = 0
    if "cursor" in args:
        cursor = args["cursor"]
        match = re.fullmatch(r"([1-9][0-9]{0,9})\.([0-9a-f]{64})", cursor) if isinstance(cursor, str) else None
        if not match or match[2] != fingerprint or int(match[1]) >= len(entries):
            raise _Failure("repository_cursor_invalid", "List this directory again to obtain a fresh cursor.")
        start = int(match[1])
    page = entries[start:start + limit]
    for entry in page:
        _check_time(deadline)
        if issue := _path_issue(boundary.root, entry["path"]):
            entry.update(content_available=False, limit_reason=issue, limit_code=issue)
    next_index = start + len(page)
    more = next_index < len(entries)
    return {"summary": f"Listed {len(page)} entries in {relative}.", "path": relative,
            "entries": page, "has_more": more, "next_cursor": f"{next_index}.{fingerprint}" if more else None,
            "page_end_cursor": f"{next_index}.{fingerprint}"}


def _walk(boundary: WorkspaceBoundary, deadline: float) -> Iterator[dict]:
    pending = [(".", boundary.root)]
    while pending:
        relative, path = pending.pop()
        children, _ = _entries(boundary, path, relative, deadline)
        directories = []
        for child in children:
            _check_time(deadline)
            if issue := _path_issue(boundary.root, child["path"]):
                yield {**child, "issue": issue}
            elif child["type"] == "directory":
                resolved, rel = _resolve(boundary, child["path"])
                directories.append((rel, resolved))
            else:
                yield child
        pending.extend(reversed(directories))


def _grep(boundary: WorkspaceBoundary, args: dict, deadline: float) -> dict:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not 2 <= len(pattern.strip()) <= 1000:
        raise _Failure("MCP_INVALID_ARGUMENTS", "Use a pattern of 2 to 1000 characters.")
    pattern = pattern.strip()
    try:
        # Keep the original grep tool's Python regex syntax and invalid-pattern literal fallback.
        re.compile(pattern, re.IGNORECASE)
    except re.error:
        pattern_to_compile = re.escape(pattern)
    except (RecursionError, OverflowError) as exc:
        raise _Failure("MCP_INVALID_ARGUMENTS", "The search expression is unsupported.") from exc
    else:
        pattern_to_compile = pattern
    try:
        matcher = regex.compile(pattern_to_compile, regex.IGNORECASE | regex.VERSION0)
    except (regex.error, OverflowError, RecursionError) as exc:
        raise _Failure("MCP_INVALID_ARGUMENTS", "The search expression is unsupported.") from exc
    matches = []
    skipped = Counter()
    scanned = 0
    reason = None
    try:
        for child in _walk(boundary, deadline):
            if child.get("issue"):
                skipped[child["issue"]] += 1
                continue
            if scanned >= MAX_SCAN_FILES:
                reason = "file_limit"
                break
            path, relative = _resolve(boundary, child["path"])
            scanned += 1
            file_matches = []

            def visit(number: int, line: str) -> None:
                if len(matches) + len(file_matches) >= MAX_MATCHES:
                    return
                visible = _redact(line)
                _check_time(deadline)
                if matcher.search(visible, timeout=max(0.000001, deadline - time.monotonic())):
                    file_matches.append({"file_path": relative, "line_number": number, "text": visible.strip()[:500]})

            try:
                _scan_text(boundary, path, relative, deadline, visit)
            except UnicodeDecodeError:
                skipped["repository_encoding_unsupported"] += 1
                continue
            except _Failure as exc:
                if exc.code == "repository_read_timeout":
                    raise
                if exc.code not in {"repository_sensitive_path", "repository_file_binary"}:
                    skipped[exc.code] += 1
                continue
            except OSError:
                skipped["repository_file_unavailable"] += 1
                continue
            matches.extend(file_matches)
            if len(matches) >= MAX_MATCHES:
                reason = "match_limit"
                break
    except TimeoutError:
        reason = "repository_read_timeout"
    except _Failure as exc:
        reason = exc.code
    except (OSError, WorkspaceViolation):
        reason = "repository_directory_unavailable"
    reason = reason or ("files_skipped" if skipped else None)
    return {
        "summary": f"Matched {len(matches)} lines in {scanned} scanned files.",
        "matches": matches, "match_count": len(matches), "scanned_files": scanned, "pattern": pattern,
        "scan_complete": reason is None, "truncated": reason is not None, "limit_reason": reason,
        "limit_code": reason,
        "skipped_files": dict(skipped),
    }


def read_repository_tool(name: str, arguments: dict, *, root: Path, repository_id: str,
                         resolved_commit: str, deadline_monotonic: float | None = None) -> dict:
    identity = {"repository_id": repository_id, "resolved_commit": resolved_commit}
    deadline = time.monotonic() + READ_TIMEOUT_SECONDS
    if deadline_monotonic is not None:
        deadline = min(deadline, deadline_monotonic)
    try:
        _check_time(deadline)
        try:
            boundary = WorkspaceBoundary(root)
        except WorkspaceViolation as exc:
            raise _Failure("repository_snapshot_unavailable", "The bound repository snapshot is unavailable.") from exc
        if name == "view_source_code":
            result = _view(boundary, arguments, deadline)
        elif name == "list_repository_files":
            result = _list(boundary, arguments, deadline, identity)
        elif name == "grep_search_pattern":
            result = _grep(boundary, arguments, deadline)
        else:
            raise _Failure("MCP_INVALID_ARGUMENTS", "Unknown repository read tool.")
        return {**identity, "status": "success", **result}
    except _Failure as exc:
        code, message = exc.code, str(exc)
    except WorkspaceViolation:
        code, message = "repository_path_invalid", "The path is outside the permitted repository boundary."
    except (FileNotFoundError, NotADirectoryError):
        code, message = "repository_file_not_found", "This path does not exist in the bound snapshot."
    except PermissionError:
        code, message = "repository_permission_denied", "Access to this path was denied."
    except UnicodeDecodeError:
        code, message = "repository_encoding_unsupported", "This file does not contain valid UTF-8."
    except OSError:
        code, message = "repository_file_unavailable", "The repository object could not be read."
    return {**identity, "status": "failed", "error_code": code, "summary": message}
