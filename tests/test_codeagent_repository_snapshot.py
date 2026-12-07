import base64
import concurrent.futures
import contextlib
import hashlib
import io
import json
import shutil
import socket
import stat
import time
import zipfile
from types import SimpleNamespace

import pytest

from app.services import codeagent_repository_snapshot as snapshot


URL = "https://github.com/org/project"
COMMIT = "a" * 40
TREE = "b" * 40
POINTER = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 1234\n"


def blob_sha(content):
    return hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()


class Response(io.BytesIO):
    def __init__(self, body=b"", status=200, **headers):
        super().__init__(body)
        self.status = status
        self.headers = headers

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


@pytest.fixture
def github(monkeypatch, tmp_path):
    credentials = tmp_path / "credentials.json"
    credentials.write_text(json.dumps({"t": {"u": "user-token", "other": "other-token"}}))
    cache = tmp_path / "cache"
    cache.mkdir()
    settings = SimpleNamespace(repository_snapshot_cache_dir=str(cache), repository_credentials_file=str(credentials))
    monkeypatch.setattr(snapshot, "get_runtime", lambda: SimpleNamespace(settings=settings))
    remote = SimpleNamespace(
        calls=[], credentials=credentials, cache=cache, settings=settings, head=COMMIT, commits={COMMIT},
        tokens={"user-token", "other-token"}, location=f"https://codeload.github.com/org/project/legacy.zip/{COMMIT}?token=short-lived",
        tree=[], files={}, archive_entries={}, downloads=0, archive_status=200,
    )

    def add_file(name, raw, exported=None):
        sha = blob_sha(raw)
        remote.tree.append({"path": name, "mode": "100644", "size": len(raw), "sha": sha})
        remote.files[sha] = raw
        remote.archive_entries[name] = (raw if exported is None else exported, stat.S_IFREG | 0o644)

    def emit(obj):
        return Response(json.dumps(obj).encode())

    @contextlib.contextmanager
    def response(host, path, token, budget):
        remote.calls.append((host, path, token))
        if host == snapshot.API:
            if token not in remote.tokens:
                yield Response(status=404)
            elif path.endswith("/commits?per_page=1"):
                yield emit([{"sha": remote.head}])
            elif "/git/commits/" in path:
                sha = path.rsplit("/", 1)[-1]
                yield emit({"sha": sha, "tree": {"sha": TREE}}) if sha in remote.commits else Response(status=404)
            elif path.endswith(f"/git/trees/{TREE}?recursive=1"):
                yield emit({"sha": TREE, "tree": remote.tree, "truncated": False})
            elif "/git/blobs/" in path:
                data = remote.files[path.rsplit("/", 1)[-1]]
                yield emit({"encoding": "base64", "content": base64.b64encode(data).decode()})
            elif path.endswith("/zipball/" + COMMIT):
                yield Response(status=302, Location=remote.location)
            else:
                pytest.fail("Unexpected GitHub request")
        else:
            assert host == snapshot.ARCHIVES and token is None
            remote.downloads += 1
            body = io.BytesIO()
            with zipfile.ZipFile(body, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("project-root/", b"")
                for name, (content, mode) in remote.archive_entries.items():
                    entry = zipfile.ZipInfo("project-root/" + name)
                    entry.external_attr = mode << 16
                    archive.writestr(entry, content)
            yield Response(body.getvalue(), status=remote.archive_status)

    monkeypatch.setattr(snapshot, "_response", response)
    remote.add_file = add_file
    add_file("README.md", "目标仓库\n".encode())
    return remote


@pytest.mark.parametrize("raw", [
    "http://github.com/a/b", "https://example.org/a/b", "https://bob:token@github.com/a/b",
    "https://github.com/a/b/tree/main", "https://github.com/a/b?token=x", "https://github.com/a/b#",
    "file:///tmp/repo", "https://github.com:8443/a/b", "https://github.com/a/%2e%2e",
    "https://github.com/a/b\n", "https://github.com/a/..", "D:/repo", "git@github.com:a/b",
])
def test_reject_non_root_addresses(raw):
    with pytest.raises(snapshot.RepositorySnapshotError) as exc:
        snapshot.normalize_repository_url(raw)
    assert exc.value.code == "repository_url_invalid"


def test_normalization_is_idempotent():
    assert snapshot.normalize_repository_url("HTTPS://GitHub.com/Org/Project.GIT/") == URL
    assert snapshot.normalize_repository_url(URL) == URL


def test_pinned_cached_read_rechecks_current_permission_and_separates_users(github):
    assert snapshot.resolve_default_commit(URL, "t", "u") == COMMIT
    first = snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    assert (first / "README.md").read_text("utf-8") == "目标仓库\n"
    assert not (first / "README.md").stat().st_mode & stat.S_IWUSR
    github.head = "c" * 40
    assert snapshot.resolve_default_commit(URL, "t", "u") == github.head
    assert snapshot.prepare_snapshot(URL, COMMIT, "t", "u") == first
    assert github.downloads == 1
    second = snapshot.prepare_snapshot(URL, COMMIT, "t", "other")
    assert second != first
    assert github.downloads == 2
    github.credentials.write_text(json.dumps({"t": {"other": "other-token"}}))
    for check in (
        lambda: snapshot.prepare_snapshot(URL, COMMIT, "t", "u"),
        lambda: snapshot.check_repository_access(URL, "t", "u", COMMIT),
        lambda: snapshot.prepare_snapshot(URL, COMMIT, "other-tenant", "other"),
    ):
        with pytest.raises(snapshot.RepositorySnapshotError) as exc:
            check()
        assert exc.value.code == "repository_permission_denied"
        assert github.calls[-1][2] is None
    assert github.downloads == 2


def test_cache_loss_rebuilds_exact_commit_and_fails_cleanly_when_gone(github):
    root = snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    def remove_cache():
        for path in [root.parent, root, *root.parent.rglob("*")]:
            path.chmod(0o700)
        shutil.rmtree(root.parent)
    github.head = "c" * 40
    remove_cache()
    assert snapshot.prepare_snapshot(URL, COMMIT, "t", "u") == root
    remove_cache()
    github.commits.clear()
    with pytest.raises(snapshot.RepositorySnapshotError):
        snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    assert not root.exists()
    assert github.downloads == 2


def test_gitlinks_lfs_and_transformed_files_report_missing_content(github):
    github.add_file("asset.dat", POINTER)
    github.add_file("hydrated.dat", POINTER, b"x" * 1234)
    github.add_file("transformed", b"$Format:%H$", b"0" * 40)
    github.add_file("ignored", b"tracked")
    del github.archive_entries["ignored"]
    github.tree.append({"path": "vendor", "mode": "160000", "sha": "c" * 40})
    root = snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    for name in ("asset.dat", "hydrated.dat"):
        assert snapshot.snapshot_path_issue(root, name) == "repository_lfs_unavailable"
        assert (root / name).read_bytes() == b""
    assert snapshot.snapshot_path_issue(root, "vendor/nested/file") == "repository_submodule_unavailable"
    for name in ("ignored", "transformed"):
        assert snapshot.snapshot_path_issue(root, name) == "repository_archive_content_unavailable"
    assert snapshot.snapshot_path_issue(root, "README.md") is None


@pytest.mark.parametrize("location", [
    "https://127.0.0.1/private", "http://codeload.github.com/org/project/legacy.zip/" + COMMIT,
    "https://codeload.github.com/another/repo/legacy.zip/" + COMMIT,
    "https://evil@codeload.github.com/org/project/legacy.zip/" + COMMIT,
    "https://codeload.github.com/org/project/legacy.zip/" + "d" * 40,
])
def test_reject_redirect_before_contact_or_publication(github, location):
    github.location = location
    with pytest.raises(snapshot.RepositorySnapshotError) as exc:
        snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    assert exc.value.code == "repository_network_denied"
    assert github.downloads == 0 and not list(github.cache.rglob("unavailable.json"))


def test_no_second_redirect(github):
    github.archive_status = 302
    with pytest.raises(snapshot.RepositorySnapshotError) as exc:
        snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    assert exc.value.code == "repository_network_denied"


@pytest.mark.parametrize("name, mode", [
    ("../outside", stat.S_IFREG), ("C:/file", stat.S_IFREG), ("a\\b", stat.S_IFREG),
    ("CON.txt", stat.S_IFREG), ("README.md", stat.S_IFLNK), ("README.md", stat.S_IFIFO),
])
def test_reject_unsafe_entries_and_discard_staging(github, name, mode):
    github.archive_entries[name] = (b"data", mode)
    with pytest.raises(snapshot.RepositorySnapshotError) as exc:
        snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    assert exc.value.code == "repository_archive_invalid"
    assert not list(github.cache.rglob("unavailable.json")) and not list(github.cache.rglob(".preparing-*"))


@pytest.mark.parametrize("setting,limit,code", [
    ("MAX_DOWNLOAD", 16, "repository_download_limit"), ("MAX_EXPANDED", 2, "repository_expanded_limit"),
    ("MAX_ENTRIES", 0, "repository_entry_limit"), ("MAX_SECONDS", 0, "repository_timeout"),
])
def test_fail_closed_on_each_resource_limit(github, monkeypatch, setting, limit, code):
    monkeypatch.setattr(snapshot, setting, limit)
    with pytest.raises(snapshot.RepositorySnapshotError) as exc:
        snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    assert exc.value.code == code
    assert not list(github.cache.rglob("unavailable.json"))


def test_mixed_public_private_dns_answers_refused(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443)),
    ])
    with pytest.raises(snapshot.RepositorySnapshotError) as exc:
        snapshot._public_addresses(snapshot.API, snapshot._Budget.start())
    assert exc.value.code == "repository_network_denied"


def test_offline_rejection_precedes_dns(monkeypatch):
    monkeypatch.setenv("CODEAGENT_GOLDEN_OFFLINE", "1")
    monkeypatch.setattr(snapshot, "_public_addresses", lambda *_: pytest.fail("real DNS"))
    with pytest.raises(snapshot.RepositorySnapshotError) as exc:
        with snapshot._response(snapshot.API, "/repos/org/project", None, snapshot._Budget(time.monotonic() + 10)):
            pytest.fail("real HTTP")
    assert exc.value.code == "repository_network_denied"


def test_concurrent_readers_publish_one_complete_snapshot(github):
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        roots = list(pool.map(lambda _: snapshot.prepare_snapshot(URL, COMMIT, "t", "u"), range(4)))
    assert len(set(roots)) == 1
    assert (roots[0] / "README.md").read_text("utf-8") == "目标仓库\n"
    assert not list(github.cache.rglob(".preparing-*"))


def test_corrupt_original_lfs_blob_has_classified_failure(github, monkeypatch):
    github.add_file("hydrated.dat", POINTER, b"x" * 1234)
    original_json = snapshot._json

    def corrupt_blob(path, *args, **kwargs):
        if "/git/blobs/" in path:
            return {"encoding": "base64", "content": "not base64!"}
        return original_json(path, *args, **kwargs)

    monkeypatch.setattr(snapshot, "_json", corrupt_blob)
    with pytest.raises(snapshot.RepositorySnapshotError) as exc:
        snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    assert exc.value.code == "repository_archive_invalid"
    assert not list(github.cache.rglob(".preparing-*"))


def test_unmounted_cache_and_unsafe_git_tree_fail_without_archive_download(github):
    github.settings.repository_snapshot_cache_dir = ""
    with pytest.raises(snapshot.RepositorySnapshotError) as exc:
        snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    assert exc.value.code == "repository_snapshot_unavailable"
    github.settings.repository_snapshot_cache_dir = str(github.cache)
    github.tree.append({"path": "escape", "mode": "120000", "sha": "c" * 40})
    with pytest.raises(snapshot.RepositorySnapshotError) as exc:
        snapshot.prepare_snapshot(URL, COMMIT, "t", "u")
    assert exc.value.code == "repository_archive_invalid"
    assert github.downloads == 0
