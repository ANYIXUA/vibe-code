"""Acquire immutable GitHub snapshots using the requesting principal's Contents permission."""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import hashlib
import http.client
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import struct
import tempfile
import threading
import time
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from app.core.network_policy import OfflineNetworkViolation, assert_network_allowed
from app.core.runtime import get_runtime
from app.services.codeagent_workspace import WINDOWS_RESERVED_NAMES
from app.services.model_governance import current_model_context


MAX_SECONDS = 60
MAX_DOWNLOAD = 100 * 1024 * 1024
MAX_EXPANDED = 300 * 1024 * 1024
MAX_ENTRIES = 20_000
CHUNK = 64 * 1024
SHA = re.compile(r"[0-9a-f]{40}")
ROOT_URL = re.compile(r"https://github\.com/([a-z0-9](?:[a-z0-9-]{0,38}))/([a-z0-9._-]{1,104})/?", re.I | re.ASCII)
API = "api.github.com"
ARCHIVES = "codeload.github.com"
_DNS_WORKERS = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="snapshot-dns")
_DNS_SLOTS = threading.BoundedSemaphore(4)


class RepositorySnapshotError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def normalize_repository_url(raw: str) -> str:
    match = ROOT_URL.fullmatch(raw.strip(" ")) if isinstance(raw, str) and len(raw) <= 250 else None
    if match:
        owner, repository = (part.lower() for part in match.groups())
        repository = repository.removesuffix(".git")
        if repository not in {"", ".", ".."} and len(repository) <= 100 and not repository.endswith(".git"):
            return f"https://github.com/{owner}/{repository}"
    raise RepositorySnapshotError("repository_url_invalid", "请提供不含凭据、分支或文件路径的 GitHub HTTPS 仓库根地址。")


@dataclass
class _Budget:
    deadline: float
    downloaded: int = 0

    @classmethod
    def start(cls):
        deadline = time.monotonic() + MAX_SECONDS
        task_deadline = current_model_context().deadline
        return cls(min(deadline, task_deadline) if task_deadline is not None else deadline)

    def remaining(self) -> float:
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise RepositorySnapshotError("repository_timeout", "准备仓库快照超时。")
        return seconds


def _credential(tenant_id, user_id) -> str | None:
    if tenant_id is None or user_id is None or not str(tenant_id).strip() or not str(user_id).strip():
        raise RepositorySnapshotError("repository_permission_denied", "缺少仓库访问身份。")
    configured = get_runtime().settings.repository_credentials_file
    if not configured:
        return None
    try:
        with Path(configured).open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError
        mapping = json.loads(raw)
        token = mapping.get(str(tenant_id), {}).get(str(user_id))
        if token is not None and (not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,1024}", token)):
            raise ValueError
        return token
    except (ValueError, AttributeError, OSError):
        raise RepositorySnapshotError("repository_authorization_unavailable", "仓库授权配置不可用。") from None


def _public_addresses(host: str, budget: _Budget):
    if not _DNS_SLOTS.acquire(timeout=budget.remaining()):
        raise RepositorySnapshotError("repository_timeout", "仓库域名解析超时。")
    future = _DNS_WORKERS.submit(socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM)
    future.add_done_callback(lambda _: _DNS_SLOTS.release())
    addresses = future.result(timeout=budget.remaining())
    for family, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if family not in {socket.AF_INET, socket.AF_INET6} or not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise RepositorySnapshotError("repository_network_denied", "仓库地址解析到受限网络。")
    return addresses


@contextlib.contextmanager
def _response(host: str, path: str, token: str | None, budget: _Budget):
    # Connect to the exact validated address while retaining TLS verification for the DNS name.
    if host not in {API, ARCHIVES} or not path.startswith("/") or path.startswith("//"):
        raise RepositorySnapshotError("repository_network_denied", "仓库下载目标不允许。")
    try:
        assert_network_allowed(host)
        for family, socktype, proto, _, address in _public_addresses(host, budget):
            raw = socket.socket(family, socktype, proto)
            try:
                raw.settimeout(budget.remaining())
                raw.connect(address)
                if ipaddress.ip_address(raw.getpeername()[0]) != ipaddress.ip_address(address[0]):
                    raise RepositorySnapshotError("repository_network_denied", "仓库连接目标发生改变。")
                break
            except OSError:
                raw.close()
            except BaseException:
                raw.close()
                raise
        else:
            raise OSError
        # Connection setup consumed part of the same absolute budget.
        raw.settimeout(budget.remaining())
        with raw, ssl.create_default_context().wrap_socket(raw, server_hostname=host) as tls:
            def interrupt():
                with contextlib.suppress(OSError):
                    tls.shutdown(socket.SHUT_RDWR)
            timer = threading.Timer(budget.remaining(), interrupt)
            timer.daemon = True
            with contextlib.closing(http.client.HTTPSConnection(host)) as connection:
                connection.sock = tls
                connection.auto_open = False
                headers = {"User-Agent": "CodeAgent-Repository", "Accept": "application/vnd.github+json"}
                if token and host == API:
                    headers["Authorization"] = f"Bearer {token}"
                timer.start()
                try:
                    connection.request("GET", path, headers=headers)
                    with connection.getresponse() as response:
                        yield response
                    budget.remaining()
                finally:
                    timer.cancel()
    except OfflineNetworkViolation:
        raise RepositorySnapshotError("repository_network_denied", "离线模式禁止访问远端仓库。") from None
    except TimeoutError:
        raise RepositorySnapshotError("repository_timeout", "准备仓库快照超时。") from None
    except (OSError, http.client.HTTPException):
        budget.remaining()
        raise RepositorySnapshotError("repository_remote_unavailable", "无法连接 GitHub 或下载未完成。") from None


def _check_status(status: int):
    if status in (401, 403, 404):
        raise RepositorySnapshotError("repository_permission_denied", "当前用户无权读取该仓库，或指定仓库/提交不可用。")
    if 300 <= status < 400:
        raise RepositorySnapshotError("repository_network_denied", "拒绝未授权的仓库重定向。")
    if status != 200:
        raise RepositorySnapshotError("repository_remote_unavailable", "GitHub 暂时无法提供指定仓库或提交。")


def _copy_response(response, output, limit: int, budget: _Budget):
    limit = min(MAX_DOWNLOAD - budget.downloaded, limit)
    size = response.getheader("Content-Length")
    if size is not None and (not size.isascii() or not size.isdecimal() or len(size) > 12 or int(size) > limit):
        raise RepositorySnapshotError("repository_download_limit", "仓库下载量超过限制。")
    received = 0
    while True:
        budget.remaining()
        chunk = response.read1(min(CHUNK, limit - received + 1))
        if not chunk:
            break
        received += len(chunk)
        budget.downloaded += len(chunk)
        if received > limit:
            raise RepositorySnapshotError("repository_download_limit", "仓库下载量超过限制。")
        output.write(chunk)
    if size is not None and received != int(size):
        raise RepositorySnapshotError("repository_remote_unavailable", "GitHub 下载未完成。")


def _json(path, token, budget, limit=1024 * 1024):
    output = io.BytesIO()
    with _response(API, path, token, budget) as response:
        _check_status(response.status)
        _copy_response(response, output, limit, budget)
    try:
        return json.loads(output.getvalue())
    except (ValueError, RecursionError):
        raise RepositorySnapshotError("repository_remote_unavailable", "GitHub 返回的版本信息无效。") from None


def _api_path(url):
    return "/repos/" + normalize_repository_url(url).removeprefix("https://github.com/")


def _valid_sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise RepositorySnapshotError("repository_commit_unavailable", "无法确认仓库提交版本。")
    return value


def resolve_default_commit(repository_url, tenant_id, user_id) -> str:
    api = _api_path(repository_url)
    # The commits endpoint defaults to the default branch and requires Contents:read.
    result = _json(api + "/commits?per_page=1", _credential(tenant_id, user_id), _Budget.start())
    return _valid_sha(result[0].get("sha") if isinstance(result, list) and result and isinstance(result[0], dict) else None)


def _commit_tree(api, commit, token, budget) -> str:
    obj = _json(f"{api}/git/commits/{_valid_sha(commit)}", token, budget)
    if not isinstance(obj, dict) or obj.get("sha") != commit or not isinstance(obj.get("tree"), dict):
        raise RepositorySnapshotError("repository_commit_unavailable", "原仓库提交已不可用。")
    return _valid_sha(obj["tree"].get("sha"))


def check_repository_access(repository_url, tenant_id, user_id, resolved_commit=None) -> None:
    if resolved_commit is None:
        resolve_default_commit(repository_url, tenant_id, user_id)
    else:
        _commit_tree(_api_path(repository_url), resolved_commit, _credential(tenant_id, user_id), _Budget.start())


def _archive_error():
    return RepositorySnapshotError("repository_archive_invalid", "仓库归档包含不安全、冲突或无效的条目。")


def _parts(path: str):
    if not isinstance(path, str) or not 1 <= len(path) <= 4096:
        raise _archive_error()
    components = path.split("/")
    if len(components) > 128:
        raise _archive_error()
    for part in components:
        stem = part.split(".", 1)[0].upper().rstrip(" ")
        if (not part or part.endswith((".", " ")) or part.casefold() == ".git"
                or stem in WINDOWS_RESERVED_NAMES or stem in {"CONIN$", "CONOUT$"}
                or re.fullmatch(r"(?:COM|LPT)[0¹²³]", stem)
                or re.search(r'[\x00-\x1f\x7f\\:*?"<>|]', part)
                or len(part.encode("utf-8")) > 255):
            raise _archive_error()
    return components


def _tree(api, tree_sha, token, budget):
    obj = _json(f"{api}/git/trees/{tree_sha}?recursive=1", token, budget, 16 * 1024 * 1024)
    if not isinstance(obj, dict) or obj.get("sha") != tree_sha or not isinstance(obj.get("tree"), list):
        raise _archive_error()
    if obj.get("truncated") is not False or len(obj["tree"]) > MAX_ENTRIES:
        raise RepositorySnapshotError("repository_entry_limit", "仓库条目数量超过限制。")
    entries = {}
    normalized_paths = set()
    for entry in obj["tree"]:
        budget.remaining()
        if not isinstance(entry, dict):
            raise _archive_error()
        name = entry.get("path")
        _parts(name)
        key = unicodedata.normalize("NFC", name).casefold()
        mode = entry.get("mode")
        if key in normalized_paths or mode not in {"100644", "100755", "040000", "160000"}:
            raise _archive_error()
        if mode in {"100644", "100755"} and (type(entry.get("size")) is not int or entry["size"] < 0):
            raise _archive_error()
        normalized_paths.add(key)
        _valid_sha(entry.get("sha"))
        entries[name] = entry
    return entries


def _download_archive(api, commit, token, budget, destination):
    with _response(API, f"{api}/zipball/{commit}", token, budget) as response:
        if response.status == 200:
            _copy_response(response, destination, MAX_DOWNLOAD, budget)
            return
        if response.status not in (301, 302, 303, 307, 308):
            _check_status(response.status)
        location = response.getheader("Location", "")
    # The API may issue a temporary signed codeload URL. Keep its query out of logs.
    expected = api.removeprefix("/repos") + f"/legacy.zip/{commit}"
    if not isinstance(location, str) or len(location) > 8192 or any(ord(c) < 33 or ord(c) >= 127 for c in location):
        raise _archive_error()
    try:
        target = urlsplit(location)
    except ValueError:
        raise _archive_error() from None
    if target.scheme != "https" or target.netloc != ARCHIVES or target.fragment or target.path.casefold() != expected:
        raise RepositorySnapshotError("repository_network_denied", "仓库归档重定向目标不允许。")
    path = target.path + ("?" + target.query if target.query else "")
    with _response(ARCHIVES, path, None, budget) as response:
        _check_status(response.status)
        _copy_response(response, destination, MAX_DOWNLOAD, budget)


def _check_zip_directory(stream, budget):
    # ZipFile builds every ZipInfo eagerly. Count real central-directory records first.
    length = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, length - 65557))
    tail = stream.read()
    end = tail.rfind(b"PK\x05\x06")
    if end < 0 or len(tail) - end < 22:
        raise _archive_error()
    disk, start_disk, disk_count, count, size, offset, comment_len = struct.unpack_from("<4H2IH", tail, end + 4)
    if (disk or start_disk or disk_count != count or len(tail) - end != 22 + comment_len
            or offset + size != length - 22 - comment_len):
        raise _archive_error()
    if count > MAX_ENTRIES + 1:
        raise RepositorySnapshotError("repository_entry_limit", "仓库归档条目数量超过限制。")
    stream.seek(offset)
    for _ in range(count):
        budget.remaining()
        header = stream.read(46)
        if len(header) != 46 or not header.startswith(b"PK\x01\x02"):
            raise _archive_error()
        fields = struct.unpack_from("<3H", header, 28)
        stream.seek(sum(fields), os.SEEK_CUR)
        if stream.tell() > offset + size:
            raise _archive_error()
    if stream.tell() != offset + size:
        raise _archive_error()


def _write_blob(archive, info, entry, target, budget):
    if entry["size"] != info.file_size:
        target.touch(exist_ok=False)
        return "repository_archive_content_unavailable"
    digest = hashlib.sha1(f"blob {info.file_size}\0".encode("ascii"))
    prefix = bytearray()
    size = 0
    with archive.open(info) as source, target.open("xb") as output:
        while chunk := source.read(CHUNK):
            budget.remaining()
            output.write(chunk)
            digest.update(chunk)
            size += len(chunk)
            if len(prefix) < 128:
                prefix.extend(chunk[:128 - len(prefix)])
    if size != info.file_size:
        raise _archive_error()
    if digest.hexdigest() != entry["sha"]:
        # GitHub can export transformed blobs, including hydrated LFS files. Never expose these as Git source.
        target.write_bytes(b"")
        return "repository_archive_content_unavailable"
    if prefix.startswith(b"version https://git-lfs.github.com/spec/v1") and size <= 1024:
        target.write_bytes(b"")
        return "repository_lfs_unavailable"
    return None


def _classify_missing_pointers(issues, entries, api, token, budget):
    # GitHub can hydrate LFS pointers when a repository owner enables archive inclusion.
    # Fetch only the small original Git blob and never dereference an LFS endpoint.
    for name, issue in issues.items():
        entry = entries[name]
        if issue != "repository_archive_content_unavailable" or not 85 <= entry["size"] <= 1024:
            continue
        obj = _json(f"{api}/git/blobs/{entry['sha']}", token, budget, 4096)
        if not isinstance(obj, dict) or obj.get("encoding") != "base64" or not isinstance(obj.get("content"), str):
            raise _archive_error()
        try:
            content = base64.b64decode("".join(obj["content"].split()), validate=True)
        except ValueError:
            raise _archive_error() from None
        digest = hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()
        if digest != entry["sha"]:
            raise _archive_error()
        if content.startswith(b"version https://git-lfs.github.com/spec/v1"):
            issues[name] = "repository_lfs_unavailable"


def _extract(stream, entries, root, budget):
    _check_zip_directory(stream, budget)
    issues = {}
    seen = set()
    total = 0
    with zipfile.ZipFile(stream) as archive:
        prefix = None
        for info in archive.infolist():
            budget.remaining()
            # orig_filename retains a NUL that ZipInfo.filename otherwise silently removes.
            parts = _parts(info.orig_filename.removesuffix("/"))
            if prefix is None:
                prefix = parts[0]
            if parts[0] != prefix or info.orig_filename in seen:
                raise _archive_error()
            seen.add(info.orig_filename)
            kind = stat.S_IFMT(info.external_attr >> 16)
            if (info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or info.flag_bits & 1 or kind not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG)
                    or (info.is_dir() and info.file_size)):
                raise _archive_error()
            if len(parts) == 1:
                if not info.is_dir():
                    raise _archive_error()
                continue
            name = "/".join(parts[1:])
            entry = entries.get(name)
            if entry is None or info.is_dir() != (entry["mode"] in {"040000", "160000"}):
                raise _archive_error()
            total += info.file_size
            if total > MAX_EXPANDED:
                raise RepositorySnapshotError("repository_expanded_limit", "仓库展开体积超过限制。")
            target = root.joinpath(*parts[1:])
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                issue = _write_blob(archive, info, entry, target, budget)
                if issue:
                    issues[name] = issue
    # Archive export-ignore may omit tracked paths. Represent these explicitly and preserve gitlinks.
    for name, entry in entries.items():
        budget.remaining()
        target = root / name
        if entry["mode"] in {"160000", "040000"}:
            target.mkdir(parents=True, exist_ok=True)
            if entry["mode"] == "160000":
                issues[name] = "repository_submodule_unavailable"
        elif not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch(exist_ok=False)
            issues[name] = "repository_archive_content_unavailable"
    return issues


def _safe_dir(path: Path):
    return path.is_dir() and not path.is_symlink() and not getattr(os.path, "isjunction", lambda _: False)(path)


@lru_cache(maxsize=16)
def _manifest(path, dev, inode, modified, size):
    try:
        obj = json.loads(path.read_bytes())
        if isinstance(obj, dict):
            return {os.path.normcase(name): issue for name, issue in obj.items()}
    except (OSError, ValueError, RecursionError):
        pass
    raise RepositorySnapshotError("repository_snapshot_unavailable", "仓库快照元数据不可用。")


def snapshot_path_issue(root, relative_path) -> str | None:
    root = Path(root)
    if root.name != "files" or not SHA.fullmatch(root.parent.name):
        return None
    manifest = root.parent / "unavailable.json"
    try:
        identity = manifest.lstat()
    except OSError:
        raise RepositorySnapshotError("repository_snapshot_unavailable", "仓库快照元数据不可用。") from None
    if not stat.S_ISREG(identity.st_mode) or identity.st_size > 16 * 1024 * 1024:
        raise RepositorySnapshotError("repository_snapshot_unavailable", "仓库快照元数据无效。")
    issues = _manifest(manifest, identity.st_dev, identity.st_ino, identity.st_mtime_ns, identity.st_size)
    path = Path(relative_path)
    for candidate in (path, *path.parents):
        issue = issues.get(os.path.normcase(candidate.as_posix()))
        if issue:
            return issue
    return None


def _readonly(root, budget):
    for directory, _, files in os.walk(root, topdown=False):
        budget.remaining()
        for filename in files:
            (Path(directory) / filename).chmod(0o444)
        Path(directory).chmod(0o555)


def _published(destination):
    if not _safe_dir(destination) or not _safe_dir(destination / "files"):
        raise RepositorySnapshotError("repository_snapshot_unavailable", "仓库快照目录不完整。")
    snapshot_path_issue(destination / "files", ".")
    return destination / "files"


def prepare_snapshot(repository_url, resolved_commit, tenant_id, user_id) -> Path:
    budget = _Budget.start()
    api = _api_path(repository_url)
    token = _credential(tenant_id, user_id)
    # Even a local cache hit must prove access to the bound commit with this user's current credential.
    tree_sha = _commit_tree(api, resolved_commit, token, budget)
    configured = get_runtime().settings.repository_snapshot_cache_dir
    cache = Path(configured) if configured else None
    if cache is None or not cache.is_absolute() or not _safe_dir(cache):
        raise RepositorySnapshotError("repository_snapshot_unavailable", "仓库快照缓存目录未挂载或不可用。")
    identity = json.dumps([str(tenant_id), str(user_id), api], ensure_ascii=True).encode("ascii")
    scope = cache / hashlib.sha256(identity).hexdigest()
    destination = scope / resolved_commit
    try:
        scope.mkdir(mode=0o700, exist_ok=True)
        if not _safe_dir(scope):
            raise _archive_error()
        if destination.exists() or destination.is_symlink():
            return _published(destination)
        entries = _tree(api, tree_sha, token, budget)
        with tempfile.TemporaryDirectory(dir=scope, prefix=".preparing-") as temporary:
            staging = Path(temporary) / "publish"
            root = staging / "files"
            root.mkdir(parents=True)
            with tempfile.TemporaryFile(dir=temporary) as stream:
                _download_archive(api, resolved_commit, token, budget, stream)
                issues = _extract(stream, entries, root, budget)
            _classify_missing_pointers(issues, entries, api, token, budget)
            (staging / "unavailable.json").write_text(json.dumps(issues, ensure_ascii=False), encoding="utf-8")
            _readonly(staging, budget)
            budget.remaining()
            try:
                staging.rename(destination)
            except OSError:
                if not destination.exists():
                    raise
            return _published(destination)
    except (zipfile.BadZipFile, UnicodeError, zlib.error, EOFError, NotImplementedError):
        raise _archive_error() from None
    except OSError:
        raise RepositorySnapshotError("repository_snapshot_unavailable", "无法读取或发布仓库快照。") from None
