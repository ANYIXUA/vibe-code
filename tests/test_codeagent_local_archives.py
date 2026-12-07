from pathlib import Path
import stat
import zipfile

import pytest

from app.services.codeagent_local_archives import extract_archives


def make_zip(path, entries):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries:
            archive.writestr(name, content)


def test_extracts_each_archive_beside_it_and_keeps_originals(tmp_path):
    folder = tmp_path / "中文 文件夹"
    folder.mkdir()
    make_zip(folder / "甲 包.zip", [("目录/a.txt", "内容"), ("empty/", "")])
    make_zip(folder / "second.ZIP", [("a.txt", "different")])
    (folder / "ignore.txt").write_text("unchanged")
    result = extract_archives(folder)
    assert result.exit_code == 0
    assert [item.status for item in result.items] == ["extracted", "extracted"]
    assert (folder / "甲 包/目录/a.txt").read_text(encoding="utf-8") == "内容"
    assert (folder / "甲 包/empty").is_dir()
    assert (folder / "second/a.txt").read_text() == "different"
    assert (folder / "甲 包.zip").is_file() and (folder / "ignore.txt").read_text() == "unchanged"
    assert not list(folder.glob(".codeagent-extract-*"))


def test_existing_destination_is_skipped_and_no_recursion(tmp_path):
    make_zip(tmp_path / "existing.zip", [("overwrite.txt", "new")])
    (tmp_path / "existing").mkdir()
    (tmp_path / "existing/overwrite.txt").write_text("old")
    make_zip(tmp_path / "existing/nested.zip", [("nested.txt", "untouched")])
    result = extract_archives(tmp_path)
    assert result.exit_code == 0 and [item.status for item in result.items] == ["skipped"]
    assert (tmp_path / "existing/overwrite.txt").read_text() == "old"
    assert not (tmp_path / "existing/nested").exists()


def test_corrupt_package_does_not_stop_batch(tmp_path):
    (tmp_path / "a.zip").write_bytes(b"not a zip")
    make_zip(tmp_path / "b.zip", [("b.txt", "ok")])
    result = extract_archives(tmp_path)
    assert result.exit_code == 1
    assert [item.status for item in result.items] == ["failed", "extracted"]
    assert not (tmp_path / "a").exists() and (tmp_path / "b/b.txt").read_text() == "ok"


def test_corrupt_lzma_stream_is_recorded_as_failed(tmp_path, monkeypatch):
    import lzma
    make_zip(tmp_path / "broken.zip", [("file", "content")])

    def broken(*args, **kwargs):
        raise lzma.LZMAError("corrupt stream")

    monkeypatch.setattr(zipfile.ZipExtFile, "read", broken)
    result = extract_archives(tmp_path)
    assert result.exit_code == 1 and result.items[0].status == "failed"
    assert list(tmp_path.iterdir()) == [tmp_path / "broken.zip"]


@pytest.mark.parametrize("name", ["../escape.txt", "/absolute.txt", "C:/drive.txt", "x/../../escape", "x\\..\\..\\escape", "x:stream", "CON", "name. "])
def test_unsafe_member_rejects_entire_package(tmp_path, name):
    make_zip(tmp_path / "unsafe.zip", [("before.txt", "first"), (name, "no")])
    result = extract_archives(tmp_path)
    assert result.exit_code == 1 and result.items[0].status == "failed"
    assert list(tmp_path.iterdir()) == [tmp_path / "unsafe.zip"]


def test_link_and_case_collision_are_rejected(tmp_path):
    with zipfile.ZipFile(tmp_path / "link.zip", "w") as archive:
        link = zipfile.ZipInfo("symlink")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "../outside")
    make_zip(tmp_path / "duplicate.zip", [("a.txt", "first"), ("A.txt", "second")])
    result = extract_archives(tmp_path)
    assert result.exit_code == 1 and all(item.status == "failed" for item in result.items)
    assert not (tmp_path / "link").exists() and not (tmp_path / "duplicate").exists()


def test_limits_and_interrupt_clean_partial_output(tmp_path, monkeypatch):
    make_zip(tmp_path / "size.zip", [("a", "a" * 20)])
    result = extract_archives(tmp_path, max_bytes=10)
    assert result.exit_code == 1 and not (tmp_path / "size").exists()
    original = zipfile.ZipExtFile.read

    def interrupt(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(zipfile.ZipExtFile, "read", interrupt)
    result = extract_archives(tmp_path)
    assert result.exit_code == 130
    assert result.items[0].status == "cancelled"
    assert list(tmp_path.iterdir()) == [tmp_path / "size.zip"]


def test_invalid_directory_and_no_archives(tmp_path):
    with pytest.raises(ValueError):
        extract_archives(tmp_path / "absent")
    result = extract_archives(tmp_path)
    assert result.exit_code == 0 and not result.items


def test_unsupported_archive_is_reported(tmp_path):
    (tmp_path / "a.rar").write_bytes(b"unsupported")
    result = extract_archives(tmp_path)
    assert result.exit_code == 1 and result.items[0].status == "unsupported"


def test_member_file_directory_collision_is_failure_not_skip(tmp_path):
    make_zip(tmp_path / "collision.zip", [("a", "file"), ("a/b.txt", "child")])
    result = extract_archives(tmp_path)
    assert result.exit_code == 1 and result.items[0].status == "failed"
    assert not (tmp_path / "collision").exists()


def test_existing_destination_link_is_skipped_without_following(tmp_path):
    make_zip(tmp_path / "existing.zip", [("a.txt", "new")])
    try:
        (tmp_path / "existing").symlink_to(tmp_path / "missing", target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation requires permission")
    result = extract_archives(tmp_path)
    assert result.exit_code == 0 and result.items[0].status == "skipped"
    assert not (tmp_path / "missing").exists()


def test_interrupt_after_publish_retains_completed_receipt(tmp_path, monkeypatch):
    from app.services import codeagent_local_archives as module
    make_zip(tmp_path / "first.zip", [("a.txt", "done")])
    make_zip(tmp_path / "next.zip", [("b.txt", "later")])
    publish = module._publish

    def interrupt(staging, destination):
        publish(staging, destination)
        raise KeyboardInterrupt

    monkeypatch.setattr(module, "_publish", interrupt)
    result = extract_archives(tmp_path)
    assert result.exit_code == 130
    assert [item.status for item in result.items] == ["extracted"]
    assert (tmp_path / "first/a.txt").read_text() == "done"
    assert not (tmp_path / "next").exists()
    assert not list(tmp_path.glob(".codeagent-extract-*"))
