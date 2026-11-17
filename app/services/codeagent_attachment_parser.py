from __future__ import annotations

import csv
import codecs
import hashlib
import io
import json
import os
import re
import stat
import sys
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile


TEXT_TYPES = frozenset({"txt", "md", "log", "py", "js", "ts", "java", "go", "json", "yaml", "csv"})
SUPPORTED_TYPES = TEXT_TYPES | {"pdf", "docx", "xlsx", "zip"}
MAX_FILE = 20 * 1024 * 1024
MAX_ZIP = 100 * 1024 * 1024
MAX_TEXT = 200_000
PARSER_VERSION = "1"
# 增加 ZIP 内可识别的文件类型时，刷新旧清单。
ZIP_MANIFEST_VERSION = "2"
PART_LENGTH = 1200
XML_LIMIT = 16 * 1024 * 1024
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


class ParseError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _decode(data: bytes) -> str:
    text = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
    if any(ord(char) < 32 and char not in "\r\n\t\f" for char in text):
        raise ParseError("unsupported_file_type")
    return text


def detect_type(name: str, head: bytes) -> str:
    extension = PurePosixPath(name).suffix.lower().lstrip(".")
    extension = "yaml" if extension == "yml" else extension
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return extension if extension in {"docx", "xlsx"} else "zip"
    if extension not in TEXT_TYPES or not head:
        raise ParseError("unsupported_file_type")
    # The prefix can end in the middle of a Unicode character.
    encoding = "utf-16" if head.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    text = codecs.getincrementaldecoder(encoding)().decode(head, final=False)
    if any(ord(char) < 32 and char not in "\r\n\t\f" for char in text):
        raise ParseError("unsupported_file_type")
    return extension


def _zip_items(archive: ZipFile, *, office: bool = False):
    items = archive.infolist()
    if len(items) > (2000 if office else 128):
        raise ParseError("zip_limit")
    names = set()
    file_names = set()
    total = compressed = count = 0
    for item in items:
        name = item.orig_filename
        parts = name.rstrip("/").split("/")
        mode = stat.S_IFMT(item.external_attr >> 16)
        if (len(parts) > (20 if office else 9) or len(name) > 512
                or any(not part or part in {".", ".."} or part.endswith((".", " "))
                       or any(ord(char) < 32 or char in '\\:<>"|?*' for char in part)
                       or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", part.split(".")[0])
                       for part in parts)
                or mode not in {0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG}
                or item.external_attr & 0x400
                or item.flag_bits & 1):
            raise ParseError("unsafe_zip")
        normalized = "/".join(parts).casefold()
        if normalized in names:
            raise ParseError("unsafe_zip")
        names.add(normalized)
        if item.is_dir():
            if item.file_size:
                raise ParseError("unsafe_zip")
            continue
        file_names.add(normalized)
        count += 1
        total += item.file_size
        compressed += item.compress_size
        if (item.file_size > (XML_LIMIT if office else MAX_FILE)
                or item.file_size > max(1, item.compress_size) * 100
                or total > MAX_ZIP or (not office and count > 20)):
            raise ParseError("zip_limit")
    if total > max(1, compressed) * 100:
        raise ParseError("zip_limit")
    if any("/".join(name.split("/")[:i]) in file_names for name in names for i in range(1, name.count("/") + 1)):
        raise ParseError("unsafe_zip")
    return items


def unpack_zip(source: Path, output: Path) -> list[dict]:
    created = []
    try:
        with ZipFile(source) as archive:
            items = _zip_items(archive)
            manifest = []
            total = 0
            for index, item in enumerate(items):
                if item.is_dir():
                    continue
                stored = str(index)
                target = output / stored
                size = 0
                head = b""
                digest = hashlib.sha256()
                with archive.open(item) as reader, target.open("xb") as writer:
                    created.append(target)
                    while chunk := reader.read(64 * 1024):
                        if not head:
                            head = chunk
                        size += len(chunk)
                        total += len(chunk)
                        if (size > min(item.file_size, MAX_FILE, max(1, item.compress_size) * 100)
                                or total > MAX_ZIP):
                            raise ParseError("zip_limit")
                        writer.write(chunk)
                        digest.update(chunk)
                if size != item.file_size:
                    raise ParseError("invalid_zip")
                try:
                    kind = detect_type(item.filename, head)
                except (ParseError, UnicodeError):
                    kind = None
                reason = ("nested_zip" if kind == "zip" else "unsupported_file_type" if kind is None else None)
                manifest.append({"name": item.filename, "entry": stored, "kind": kind, "error": reason,
                                 "sha256": digest.hexdigest()})
                if reason:
                    target.unlink()
            return manifest
    except (ParseError, BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
        for target in created:
            target.unlink(missing_ok=True)
        if isinstance(exc, ParseError):
            raise
        raise ParseError("invalid_zip") from exc


def _xml(archive: ZipFile, name: str):
    from defusedxml.ElementTree import fromstring
    return fromstring(archive.read(name), forbid_dtd=True, forbid_entities=True, forbid_external=True)


def _office(path: Path, kind: str):
    with ZipFile(path) as archive:
        _zip_items(archive, office=True)
        if kind == "docx":
            document = _xml(archive, "word/document.xml")
            body = document.find(f"{WORD}body")
            if body is None:
                raise ParseError("invalid_document")
            for index, child in enumerate(body, 1):
                if child.tag == f"{WORD}tbl":
                    for row, element in enumerate(child.findall(f"{WORD}tr"), 1):
                        cells = ["".join(cell.itertext()) for cell in element.findall(f"{WORD}tc")]
                        yield f"表格块 {index}，第 {row} 行", " | ".join(cells)
                elif child.tag == f"{WORD}p":
                    yield f"第 {index} 个正文块", "".join(node.text or "" for node in child.iter(f"{WORD}t"))
            return
        workbook = _xml(archive, "xl/workbook.xml")
        relationships = _xml(archive, "xl/_rels/workbook.xml.rels")
        targets = {row.get("Id"): row.get("Target", "") for row in relationships
                   if row.get("TargetMode") != "External" and row.get("Type", "").endswith("/worksheet")}
        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = ["".join(node.text or "" for node in item.iter(f"{SHEET}t"))
                       for item in _xml(archive, "xl/sharedStrings.xml")]
        for sheet in workbook.iter(f"{SHEET}sheet"):
            target = targets.get(sheet.get(f"{REL}id"), "")
            target = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
            if not re.fullmatch(r"xl/worksheets/[^/]+\.xml", target):
                raise ParseError("invalid_document")
            name = sheet.get("name", "")[:128]
            for row in _xml(archive, target).iter(f"{SHEET}row"):
                for cell in row.findall(f"{SHEET}c"):
                    location = cell.get("r", "")
                    if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", location):
                        raise ParseError("invalid_document")
                    formula = cell.find(f"{SHEET}f")
                    value = cell.findtext(f"{SHEET}v") or ""
                    if formula is not None:
                        value = "=" + (formula.text or "")
                    elif cell.get("t") == "s":
                        if not value.isdecimal() or int(value) >= len(strings):
                            raise ParseError("invalid_document")
                        value = strings[int(value)]
                    elif cell.get("t") == "inlineStr":
                        value = "".join(node.text or "" for node in cell.iter(f"{SHEET}t"))
                    yield f"工作表 {name}，{location}", value


def _validate_yaml(text: str) -> None:
    import yaml
    depth = nodes = 0
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        if isinstance(event, yaml.events.AliasEvent):
            raise ParseError("invalid_document")
        if isinstance(event, yaml.events.CollectionStartEvent):
            depth += 1
        elif isinstance(event, yaml.events.CollectionEndEvent):
            depth -= 1
        if isinstance(event, yaml.events.NodeEvent):
            nodes += 1
            tag = getattr(event, "tag", None)
            if depth > 64 or nodes > 100_000 or (tag and not tag.startswith("tag:yaml.org,2002:")):
                raise ParseError("invalid_document")


def _lines(text: str, *, as_csv: bool = False):
    rows = csv.reader(io.StringIO(text, newline=""), strict=True) if as_csv else text.splitlines()
    start = stop = columns = size = 0
    pending = []
    for index, row in enumerate(rows, 1):
        row_columns = 0
        if as_csv:
            row_columns = len(row)
            row = " | ".join(row)
        if pending and size + len(row) > PART_LENGTH:
            location = f"第 {start}–{stop} 行"
            yield location + (f"，第 1–{columns} 列" if as_csv else ""), "\n".join(pending)
            pending, size, columns = [], 0, 0
        columns = max(columns, row_columns)
        if not pending:
            start = index
        pending.append(row)
        stop = index
        size += len(row) + 1
    if pending:
        yield f"第 {start}–{stop} 行" + (f"，第 1–{columns} 列" if as_csv else ""), "\n".join(pending)


def _segments(path: Path, kind: str):
    if kind == "pdf":
        import pymupdf
        with pymupdf.open(path, filetype="pdf") as document:
            if document.needs_pass:
                raise ParseError("encrypted_document")
            if document.is_repaired:
                raise ParseError("invalid_document")
            for index, page in enumerate(document, 1):
                yield f"第 {index} 页", page.get_text(sort=True)
    elif kind in {"docx", "xlsx"}:
        yield from _office(path, kind)
    elif kind in TEXT_TYPES:
        text = _decode(path.read_bytes())
        if kind == "json":
            stack = [(json.loads(text), 0)]
            count = 0
            while stack:
                value, depth = stack.pop()
                count += 1
                if depth > 64 or count > 100_000:
                    raise ParseError("invalid_document")
                if isinstance(value, (list, dict)):
                    stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value))
        elif kind == "yaml":
            _validate_yaml(text)
        yield from _lines(text, as_csv=kind == "csv")
    else:
        raise ParseError("unsupported_file_type")


def parse_file(path: Path, kind: str, remaining: int) -> dict:
    result = []
    used = 0
    truncated = False
    try:
        for location, text in _segments(path, kind):
            if not text.strip():
                continue
            for offset in range(0, len(text), PART_LENGTH):
                if used >= remaining or len(result) >= 2000:
                    truncated = True
                    break
                part = text[offset:offset + min(PART_LENGTH, remaining - used)]
                used += len(part)
                result.append({"location": location, "text": part})
                if offset + len(part) < min(offset + PART_LENGTH, len(text)):
                    truncated = True
                    break
            if truncated:
                break
    except ParseError:
        raise
    except Exception as exc:
        raise ParseError("invalid_document") from exc
    if not result and not truncated:
        raise ParseError("no_extractable_text")
    return {"segments": result, "characters": used, "truncated": truncated}


def _limit_process(source: Path, output: Path, parent: int, lib):
    if sys.platform != "linux":
        return
    import ctypes
    import errno
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE, MAX_FILE))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, 9, 0, 0, 0) or os.getppid() != parent:
        raise ParseError("parser_unavailable")

    class Ruleset(ctypes.Structure):
        _fields_ = [("access", ctypes.c_uint64)]

    class PathRule(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]

    # Landlock ABI 3 covers truncation. Deny filesystem reads/writes outside the input and output.
    create_ruleset, add_rule, restrict_self = 444, 445, 446
    if libc.syscall(create_ruleset, 0, 0, 1) < 3 or libc.prctl(38, 1, 0, 0, 0):
        raise ParseError("parser_unavailable")
    access_mask = (1 << 15) - 1
    output_access = (1 << 1) | (1 << 2) | (1 << 3) | (1 << 5) | (1 << 8) | (1 << 14)
    ruleset = Ruleset(access_mask)
    descriptor = libc.syscall(create_ruleset, ctypes.byref(ruleset), ctypes.sizeof(ruleset), 0)
    if descriptor < 0:
        raise ParseError("parser_unavailable")
    try:
        for path, access in ((source, 1 << 2), (output, output_access)):
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = PathRule(access, fd)
                if libc.syscall(add_rule, descriptor, 1, ctypes.byref(rule), 0):
                    raise ParseError("parser_unavailable")
            finally:
                os.close(fd)
        if libc.syscall(restrict_self, descriptor, 0):
            raise ParseError("parser_unavailable")
    finally:
        os.close(descriptor)
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    policy = lib.seccomp_init(0x7FFF0000)
    if not policy:
        raise ParseError("parser_unavailable")
    try:
        for name in (b"socket", b"socketpair", b"connect", b"execve", b"execveat",
                     b"clone", b"clone3", b"fork", b"vfork", b"ptrace", b"pidfd_getfd",
                     b"process_vm_readv", b"process_vm_writev", b"io_uring_setup", b"kill", b"tkill", b"tgkill"):
            number = lib.seccomp_syscall_resolve_name(name)
            if number >= 0 and lib.seccomp_rule_add(policy, 0x00050000 | errno.EPERM, number, 0) != 0:
                raise ParseError("parser_unavailable")
        if lib.seccomp_load(policy) != 0:
            raise ParseError("parser_unavailable")
    finally:
        lib.seccomp_release(policy)


def main():
    operation, raw_source, raw_output, kind, budget, parent = sys.argv[1:]
    source, output = Path(raw_source), Path(raw_output)
    try:
        # Load parser code and shared libraries before constraining read access.
        import ctypes
        import encodings.cp437
        import encodings.utf_16
        import encodings.utf_16_be
        import encodings.utf_16_le
        import encodings.utf_8_sig
        if kind == "pdf":
            import pymupdf
            pymupdf.TOOLS.mupdf_warnings(reset=True)
        elif kind in {"docx", "xlsx"}:
            import defusedxml.ElementTree
        elif kind == "yaml":
            import yaml
        lib = ctypes.CDLL("libseccomp.so.2") if sys.platform == "linux" else None
        _limit_process(source, output, int(parent), lib)
        result = {"entries": unpack_zip(source, output)} if operation == "unpack" else parse_file(source, kind, int(budget))
    except ParseError as exc:
        result = {"error": exc.code}
    (output / "result.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
