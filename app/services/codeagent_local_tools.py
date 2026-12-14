"""Tool effects for the Git worktree explicitly selected in the local CLI."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from difflib import unified_diff
from pathlib import Path, PureWindowsPath

import regex
from jsonschema import Draft202012Validator

from app.services.codeagent_mcp_tools import (
    MCPToolDefinition,
    bound_mcp_result_payload,
    redact_sensitive_data,
)
from app.services.codeagent_repository_reader import (
    MAX_FILE_BYTES,
    MAX_MATCHES,
    MAX_SCAN_FILES,
    MAX_VIEW_BYTES,
    READ_TIMEOUT_SECONDS,
    _Failure,
    _PRIVATE_KEY_HEADER,
    _check_path,
    _entries,
    _resolve as _resolve_repository_path,
    _scan_text,
    _sensitive,
    _signature,
    _unsafe_object,
    _utf8_prefix,
    _view,
)
from app.services.codeagent_tool_gateway import ToolCallRequest, ToolObservation, tool_constraint_violations
from app.services.codeagent_workspace import WorkspaceBoundary, WorkspaceViolation
from app.services.codeagent_evidence import EVIDENCE_CONTRACTS, EvidenceContract, EvidenceSelector


_PATH = {"type": "string", "minLength": 1, "maxLength": 4096}
_TEXT = {"type": "string", "maxLength": MAX_FILE_BYTES}
_HASH = {"type": "string", "pattern": "^[a-fA-F0-9]{64}$"}
_LINE = {"type": "integer", "minimum": 1}
_MAX_DIFF_LINES = 4000
_MAX_PATH_ENTRIES = 200
_CONTROL_BYTES = re.compile(rb"[\x00-\x08\x0e-\x1f]")


def _schema(properties: dict, *required: str) -> dict:
    return {
        "type": "object", "properties": properties, "required": list(required),
        "additionalProperties": False,
    }


def _resolve(boundary: WorkspaceBoundary, path: str) -> tuple[Path, str]:
    resolved, relative = _resolve_repository_path(boundary, path)
    if _sensitive(boundary, Path(relative)):
        raise _Failure("repository_sensitive_path", "This repository path is restricted.")
    return resolved, relative


_REPLACE = _schema(
    {"operation": {"const": "replace"}, "file_path": _PATH, "expected_hash": _HASH,
     "old_text": {**_TEXT, "minLength": 1}, "new_text": _TEXT},
    "operation", "file_path", "expected_hash", "old_text", "new_text",
)
_CREATE = _schema(
    {"operation": {"const": "create"}, "file_path": _PATH, "content": _TEXT},
    "operation", "file_path", "content",
)
_DEFINITIONS = {
    definition.name: definition for definition in (
        MCPToolDefinition(
            "list_repository_files", "List a directory in the selected local worktree.",
            _schema({"path": _PATH, "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_PATH_ENTRIES},
                     "cursor": {"type": "string", "maxLength": 80}}),
        ),
        MCPToolDefinition(
            "grep_search_pattern", "Search UTF-8 text in the selected local worktree.",
            _schema({"pattern": {"type": "string", "minLength": 2, "maxLength": 1000}, "path": _PATH}, "pattern"),
        ),
        MCPToolDefinition(
            "view_source_code", "Read numbered lines and the actual SHA-256 of a local file. Read the full replacement span before editing.",
            _schema({"file_path": _PATH, "line_start": _LINE, "line_end": _LINE,
                     "expected_content_sha256": _HASH}, "file_path"),
        ),
        MCPToolDefinition(
            "apply_patch", "Create a UTF-8 file or replace one unique, previously read text span. "
            "For replace, use expected_hash from view_source_code. For create, supply content and an absent target.",
            {"type": "object", "properties": {**_CREATE["properties"], **_REPLACE["properties"],
             "operation": {"enum": ["create", "replace"]}}, "oneOf": [_CREATE, _REPLACE]},
            risk_tier="T3", side_effect=True,
        ),
        MCPToolDefinition(
            "git_diff", "Show changes written this run, compared with the bytes present before the first write.",
            _schema({"file_path": _PATH}),
        ),
        MCPToolDefinition(
            "run_test", "Request an authorized test argv in the selected worktree.",
            _schema({"argv": {"type": "array", "minItems": 1, "maxItems": 64,
                              "items": {"type": "string", "minLength": 1, "maxLength": 4096}}}, "argv"),
            risk_tier="T3", side_effect=True,
        ),
    )
}
_VALIDATORS = {name: Draft202012Validator(tool.input_schema) for name, tool in _DEFINITIONS.items()}

# Local mutable worktrees have no remote repository/commit identity. These
# contracts describe observed local effects, without inventing command exits.
LOCAL_EVIDENCE_CONTRACTS = {
    "view_source_code": EVIDENCE_CONTRACTS["view_source_code"],
    "grep_search_pattern": EVIDENCE_CONTRACTS["grep_search_pattern"],
    "list_repository_files": EvidenceContract("local-directory-v1", (EvidenceSelector(
        ("entries",), fields=("name", "path", "type"), required=("name", "path", "type"),
    ),)),
    "apply_patch": EvidenceContract("local-patch-v1", (EvidenceSelector(
        (), many=False, fields=("changed_files", "before_sha256", "after_sha256", "change_sequence"),
        required=("changed_files", "after_sha256", "change_sequence"),
        field_types=(("changed_files", "string_array"), ("before_sha256", "nullable_string"),
                     ("after_sha256", "string"), ("change_sequence", "integer")),
    ),)),
    "git_diff": EvidenceContract("local-diff-v1", (EvidenceSelector(
        (), many=False, fields=("changed_files", "diff", "change_sequence"),
        required=("changed_files", "diff", "change_sequence"),
        field_types=(("changed_files", "string_array"), ("diff", "string"), ("change_sequence", "integer")),
    ),)),
    "run_test": EvidenceContract("local-check-v1", (EvidenceSelector(
        (), many=False, fields=("argv", "exit_code", "output", "change_sequence"),
        required=("argv", "exit_code"), field_types=(("argv", "string_array"), ("exit_code", "integer")),
    ),)),
}


@dataclass
class _WrittenFile:
    before: str | None
    after: str


class LocalToolGateway:
    def __init__(
        self, root: Path, *, read_only: bool = False, checks=None,
        deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self.boundary = WorkspaceBoundary(root)
        self.read_only = read_only
        self.checks = checks
        self.deadline = deadline
        self.cancelled = cancelled
        self.changes: list[dict] = []
        self.read_generation = 0
        self.test_records: list[dict] = []
        self._visible: dict[str, tuple[str, dict[int, str]]] = {}
        self._written: dict[str, _WrittenFile] = {}

    @property
    def change_sequence(self) -> int:
        return len(self.changes)

    def tool_definitions(self) -> list[dict]:
        definitions = []
        for definition in _DEFINITIONS.values():
            if self.read_only and definition.side_effect:
                continue
            serialized = asdict(definition)
            serialized.pop("evidence_contract")
            definitions.append(serialized)
        return definitions

    def _check_active(self, deadline: float | None = None) -> None:
        if self.cancelled and self.cancelled():
            raise _Failure("local_cancelled", "The local run was cancelled.")
        if deadline is None:
            deadline = self.deadline
        if deadline is not None and time.monotonic() >= deadline:
            raise _Failure("local_deadline", "The local tool deadline was reached.")

    def execute(self, request: ToolCallRequest) -> ToolObservation:
        name = request.tool_name
        tool = _DEFINITIONS.get(name)
        args = request.arguments
        status, permission = "succeeded", "allow"
        code = None
        try:
            self._check_active()
            if tool is None:
                raise _Failure("MCP_INVALID_ARGUMENTS", "Unknown local tool.")
            if self.read_only and tool.side_effect:
                raise _Failure("local_read_only", "This tool is disabled in read-only mode.")
            if not _VALIDATORS[name].is_valid(args):
                raise _Failure("MCP_INVALID_ARGUMENTS", "Arguments do not match the local tool schema.")
            blocked = tool_constraint_violations(request, side_effect=tool.side_effect, local=True)
            if blocked:
                return ToolObservation(request.tool_call_id, name, "permission_denied", "deny", False,
                                       {"constraint_ids": list(blocked)}, "USER_CONSTRAINT_BLOCKED")
            deadline = time.monotonic() + READ_TIMEOUT_SECONDS
            if self.deadline is not None:
                deadline = min(deadline, self.deadline)
            if name == "run_test":
                result, status, code = self._run_test(args["argv"])
                if status == "permission_denied":
                    permission = "deny"
            else:
                result = self._dispatch(name, args, deadline)
        except _Failure as exc:
            code = exc.code
            if code == "local_edit_conflict":
                self.read_generation += 1
            status = "failed"
            if code in {"local_read_only", "local_check_unavailable"}:
                status, permission = "permission_denied", "deny"
            result = {"summary": str(exc)}
        except WorkspaceViolation:
            status, code = "failed", "repository_path_invalid"
            result = {"summary": "The path is outside the permitted worktree boundary."}
        except UnicodeError:
            status, code = "failed", "repository_encoding_unsupported"
            result = {"summary": "Only valid UTF-8 text files are supported."}
        except OSError:
            status, code = "failed", "local_file_unavailable"
            result = {"summary": "The requested local file operation could not be completed."}
        if code:
            result["error_code"] = code
        public = bound_mcp_result_payload(
            {"status": status, **result}, max_bytes=tool.max_result_bytes if tool else 65536
        )
        return ToolObservation(request.tool_call_id, name, status, permission, False, public, code)

    def _dispatch(self, name: str, args: dict, deadline: float) -> dict:
        if name == "view_source_code":
            _resolve(self.boundary, args["file_path"])
            result = _view(
                self.boundary, args, deadline, require_materialized=False,
                check_cancelled=lambda: self._check_active(deadline),
            )
            self._check_active(deadline)
            path, version = result["file_path"], result["content_sha256"]
            known_version, visible = self._visible.get(path, (version, {}))
            if known_version != version:
                visible = {}
            if not result["line_truncated"]:
                visible.update((item["line_number"], item["text"]) for item in result["lines"])
            self._visible[path] = (version, visible)
            return result
        if name == "list_repository_files":
            return self._list(args, deadline)
        if name == "grep_search_pattern":
            return self._grep(args, deadline)
        if name == "apply_patch":
            return self._patch(args, deadline)
        return self._diff(args, deadline)

    def _list(self, args: dict, deadline: float) -> dict:
        path, relative = _resolve(self.boundary, args.get("path", "."))
        entries, signature = _entries(self.boundary, path, relative, deadline)
        self._check_active(deadline)
        fingerprint = hashlib.sha256(json.dumps([relative, signature, entries]).encode()).hexdigest()
        offset = 0
        if "cursor" in args:
            match = re.fullmatch(r"([1-9][0-9]{0,9})\.([a-f0-9]{64})", args["cursor"])
            if match is None or match[2] != fingerprint or int(match[1]) >= len(entries):
                raise _Failure("repository_cursor_invalid", "List this directory again to obtain a fresh cursor.")
            offset = int(match[1])
        limit = args.get("limit", 100)
        page = []
        size = 0
        for entry in entries[offset:offset + limit]:
            cost = len(json.dumps(entry, ensure_ascii=False).encode("utf-8")) + 1
            if size + cost > MAX_VIEW_BYTES and page:
                break
            size += cost
            page.append(entry)
        next_offset = offset + len(page)
        has_more = next_offset < len(entries)
        return {
            "path": relative, "entries": page, "has_more": has_more,
            "next_cursor": f"{next_offset}.{fingerprint}" if has_more else None,
        }

    def _walk(self, relative: str, deadline: float) -> Iterator[dict]:
        pending = [relative]
        directories = 0
        while pending:
            self._check_active(deadline)
            if directories >= MAX_SCAN_FILES:
                raise _Failure("directory_limit", "The search directory limit was reached.")
            path, current = _resolve(self.boundary, pending.pop())
            children, _ = _entries(self.boundary, path, current, deadline)
            directories += 1
            for child in children:
                if child["type"] == "directory":
                    pending.append(child["path"])
                else:
                    yield child

    def _grep(self, args: dict, deadline: float) -> dict:
        _, relative = _resolve(self.boundary, args.get("path", "."))
        pattern = args["pattern"].strip()
        if len(pattern) < 2:
            raise _Failure("MCP_INVALID_ARGUMENTS", "Use a pattern of at least two characters.")
        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error:
            pattern = re.escape(pattern)
        except (OverflowError, RecursionError) as exc:
            raise _Failure("MCP_INVALID_ARGUMENTS", "The search expression is unsupported.") from exc
        try:
            matcher = regex.compile(pattern, regex.IGNORECASE | regex.VERSION0)
        except (regex.error, RecursionError, OverflowError) as exc:
            raise _Failure("MCP_INVALID_ARGUMENTS", "The search expression is unsupported.") from exc
        matches, scanned, size = [], 0, 0
        reason = None
        try:
            for child in self._walk(relative, deadline):
                if scanned >= MAX_SCAN_FILES:
                    reason = "file_limit"
                    break
                path, relative_file = _resolve(self.boundary, child["path"])
                scanned += 1
                file_matches = []

                def visit(number: int, line: str) -> None:
                    self._check_active(deadline)
                    if len(file_matches) + len(matches) >= MAX_MATCHES:
                        return
                    visible = redact_sensitive_data(line)
                    if matcher.search(visible, timeout=max(0.000001, deadline - time.monotonic())):
                        file_matches.append({
                            "file_path": relative_file, "line_number": number,
                            "text": _utf8_prefix(visible.strip(), 500),
                        })

                try:
                    info = _scan_text(self.boundary, path, relative_file, deadline, visit)
                except (OSError, UnicodeError, WorkspaceViolation):
                    continue
                except _Failure as exc:
                    if exc.code in {"local_deadline", "local_cancelled", "repository_read_timeout"}:
                        raise
                    continue
                for match in file_matches:
                    match["content_sha256"] = info.sha256
                    size += len(json.dumps(match, ensure_ascii=False).encode("utf-8")) + 1
                    if size > MAX_VIEW_BYTES:
                        reason = "byte_limit"
                        break
                    matches.append(match)
                if reason or len(matches) >= MAX_MATCHES:
                    reason = reason or "match_limit"
                    break
        except TimeoutError:
            reason = "repository_read_timeout"
        except _Failure as exc:
            if exc.code == "local_cancelled":
                raise
            reason = exc.code
        return {
            "matches": matches, "match_count": len(matches), "scanned_files": scanned,
            "scan_complete": reason is None, "truncated": reason is not None, "limit_reason": reason,
        }

    def _patch(self, args: dict, deadline: float) -> dict:
        path, relative = _resolve(self.boundary, args["file_path"])
        creating = args["operation"] == "create"
        if creating:
            if path.exists():
                raise _Failure("local_edit_conflict", "The create target already exists.")
            updated, before, before_hash, signature = args["content"], None, None, None
        else:
            before_hash = args["expected_hash"].lower()
            evidence = self._visible.get(relative)
            if evidence is None or evidence[0] != before_hash:
                raise _Failure("local_edit_conflict", "Read the target version before replacing text.")
            before, signature = self._read_for_edit(path, relative, before_hash)
            normalized = before.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
            old = args["old_text"].replace("\r\n", "\n").replace("\r", "\n")
            position = normalized.find(old)
            if position < 0 or normalized.find(old, position + 1) >= 0:
                raise _Failure("local_edit_conflict", "old_text must match exactly once.")
            first_line = normalized.count("\n", 0, position) + 1
            last_line = first_line + old.count("\n")
            if old.endswith("\n"):
                last_line -= 1
            source_lines = normalized.split("\n")
            if any(evidence[1].get(number) != source_lines[number - 1]
                   for number in range(first_line, last_line + 1)):
                raise _Failure("local_edit_conflict", "Read every line of the unredacted replacement span first.")
            updated = self._replace_preserving_endings(before, position, old, args["new_text"])
        encoded = updated.encode("utf-8")
        _validate_text(encoded)
        after_hash = hashlib.sha256(encoded).hexdigest()
        changed = creating or before_hash != after_hash
        if changed:
            sequence = self.change_sequence + 1
            if previous := self._written.get(relative):
                before = previous.before
            change = {
                "file_path": relative, "before_sha256": before_hash, "after_sha256": after_hash,
                "change_sequence": sequence,
            }

            def record_write() -> None:
                self._written[relative] = _WrittenFile(before, updated)
                self.changes.append(change)
                self._visible.pop(relative, None)

            self._write(path, relative, encoded, signature, deadline, record_write)
        return {
            "changed": changed, "file_path": relative, "changed_files": [relative] if changed else [],
            "before_sha256": before_hash, "after_sha256": after_hash, "change_sequence": self.change_sequence,
        }

    def _read_for_edit(self, path: Path, relative: str, expected: str) -> tuple[str, tuple[int, ...]]:
        before = path.lstat()
        if _unsafe_object(before) or not stat.S_ISREG(before.st_mode) or before.st_size > MAX_FILE_BYTES:
            raise _Failure("local_edit_conflict", "The replacement target must be a bounded regular text file.")
        signature = _signature(before)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
        try:
            initial = _signature(os.fstat(descriptor))
            if initial[:-1] != signature[:-1]:
                raise _Failure("local_edit_conflict", "The target changed before it could be read.")
            _check_path(self.boundary, relative, signature)
            payload = self.boundary._read_descriptor(descriptor, max_bytes=MAX_FILE_BYTES)
            if _signature(os.fstat(descriptor)) != initial:
                raise _Failure("local_edit_conflict", "The target changed while it was being read.")
        finally:
            os.close(descriptor)
        _check_path(self.boundary, relative, signature)
        if hashlib.sha256(payload).hexdigest() != expected:
            raise _Failure("local_edit_conflict", "The target version changed. Read it again before editing.")
        _validate_text(payload)
        return payload.decode("utf-8"), signature

    @staticmethod
    def _replace_preserving_endings(source: str, position: int, old: str, replacement: str) -> str:
        bom = "\ufeff" if source.startswith("\ufeff") else ""
        source = source[len(bom):]
        first, last = position, position + len(old)
        for ending in re.finditer(r"\r\n", source):
            if ending.start() >= last:
                break
            last += 1
            if ending.start() < first:
                first += 1
        newline = re.search(r"\r\n|\r|\n", source[first:last]) or re.search(r"\r\n|\r|\n", source)
        selected_newline = newline[0] if newline else "\n"
        updated = re.sub(r"\r\n|\r|\n", lambda _: selected_newline, replacement)
        return bom + source[:first] + updated + source[last:]

    def _write(
        self, path: Path, relative: str, content: bytes, signature: tuple[int, ...] | None,
        deadline: float, record_write: Callable[[], None],
    ) -> None:
        parent = self.boundary.resolve(Path(relative).parent)
        parent_identity = _signature(parent.lstat())[:2]
        self._check_active(deadline)
        descriptor, name = tempfile.mkstemp(prefix=".codeagent-write-", dir=parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            self._check_active(deadline)
            current_parent = self.boundary.resolve(Path(relative).parent)
            if _signature(current_parent.lstat())[:2] != parent_identity or self.boundary.resolve(relative, must_exist=False) != path:
                raise WorkspaceViolation("target path changed before write")
            staged_identity = _signature(temporary.lstat())[:2]
            published = False
            try:
                if signature is None:
                    if os.name == "nt":
                        os.rename(temporary, path)
                    else:
                        os.link(temporary, path)
                else:
                    os.chmod(temporary, stat.S_IMODE(signature[2]))
                    _check_path(self.boundary, relative, signature)
                    os.replace(temporary, path)
                published = True
            except FileExistsError as exc:
                raise _Failure("local_edit_conflict", "The create target already exists.") from exc
            except KeyboardInterrupt:
                # A signal can arrive after the atomic rename/link but before Python resumes.
                try:
                    published = _signature(path.lstat())[:2] == staged_identity
                except OSError:
                    pass
                raise
            finally:
                if published:
                    record_write()
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _diff(self, args: dict, deadline: float) -> dict:
        selected = None
        if "file_path" in args:
            _, selected = _resolve(self.boundary, args["file_path"])
        chunks, paths, size = [], [], 0
        truncated = False
        for path, change in self._written.items():
            self._check_active(deadline)
            if selected is not None and path != selected or change.before == change.after:
                continue
            paths.append(path)
            if size >= MAX_VIEW_BYTES:
                truncated = True
                continue
            before = (change.before or "").splitlines(keepends=True)
            after = change.after.splitlines(keepends=True)
            if max(len(before), len(after)) > _MAX_DIFF_LINES:
                truncated = True
                continue
            if change.before is None and not change.after:
                lines = iter(("--- /dev/null\n", f"+++ b/{path}\n"))
            else:
                lines = unified_diff(
                    before, after, fromfile="/dev/null" if change.before is None else f"a/{path}",
                    tofile=f"b/{path}", n=0,
                )
            for line in lines:
                self._check_active(deadline)
                visible = redact_sensitive_data(line)
                if not visible.endswith("\n"):
                    visible += "\n\\ No newline at end of file\n"
                encoded = visible.encode("utf-8")
                if len(encoded) > MAX_VIEW_BYTES - size:
                    chunks.append(_utf8_prefix(visible, MAX_VIEW_BYTES - size))
                    size = MAX_VIEW_BYTES
                    truncated = True
                    break
                chunks.append(visible)
                size += len(encoded)
        return {
            "file_path": selected, "diff": "".join(chunks), "changed_files": paths,
            "change_sequence": self.change_sequence, "truncated": truncated,
        }

    def _run_test(self, argv: list[str]) -> tuple[dict, str, str | None]:
        if self.checks is None:
            raise _Failure("local_check_unavailable", "No local test runner has been configured.")
        record = self.checks.run(argv, change_sequence=self.change_sequence)
        self.test_records.append(record)
        check_status = record["status"]
        denied = check_status in {"denied", "invalid"}
        status = "permission_denied" if denied else "failed"
        if check_status == "passed":
            status = "succeeded"
        result = {**record, "check_status": check_status, "status": status}
        if check_status in {"passed", "failed"} and (target := self._pytest_target(argv)):
            result["test_target"] = target
        return result, status, None if status == "succeeded" else f"local_check_{check_status}"

    def _pytest_target(self, argv: list[str]) -> str | None:
        executable = PureWindowsPath(argv[0]).name.casefold().removesuffix(".exe")
        if executable == "pytest":
            arguments = argv[1:]
        elif re.fullmatch(r"python(?:3(?:\.\d+)?)?", executable) and argv[1:3] == ["-m", "pytest"]:
            arguments = argv[3:]
        else:
            return None
        targets = []
        options_done = False
        for argument in arguments:
            if not options_done and argument == "--":
                options_done = True
            elif not options_done and argument.startswith("-"):
                if argument not in {"-q", "-qq", "-v", "-vv", "-x", "-s", "--quiet", "--verbose"}:
                    return None
            else:
                targets.append(argument)
        if len(targets) != 1:
            return None
        path, marker, nodeid = targets[0].partition("::")
        try:
            resolved, relative = _resolve(self.boundary, path)
            if not resolved.exists():
                return None
        except (WorkspaceViolation, _Failure, OSError):
            return None
        return f"{relative}{marker}{nodeid}"


def _validate_text(payload: bytes) -> None:
    if len(payload) > MAX_FILE_BYTES:
        raise _Failure("repository_file_too_large", "The text exceeds the local file size limit.")
    if _CONTROL_BYTES.search(payload):
        raise _Failure("repository_file_binary", "Only UTF-8 text files are supported.")
    if _PRIVATE_KEY_HEADER.search(payload.decode("utf-8")):
        raise _Failure("repository_sensitive_path", "Private key material cannot be edited.")
