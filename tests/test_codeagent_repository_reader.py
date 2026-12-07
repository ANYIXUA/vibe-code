import hashlib
import json
import os
import time
from pathlib import Path

import pytest


REPO = {"repository_id": "repo-a", "resolved_commit": "a" * 40}


def call(root, name, args, **context):
    from app.services import codeagent_repository_reader as reader

    return reader.read_repository_tool(name, args, root=root, **(REPO | context))


def view(root, path, **args):
    return call(root, "view_source_code", {"file_path": path, **args})


def test_source_preserves_raw_hash_and_returns_real_visible_lines(tmp_path):
    body = "\ufeff一\r\npassword=example-value\r三\n四".encode()
    (tmp_path / "book").write_bytes(body)
    result = view(tmp_path, "book", line_start=2, line_end=3)
    assert result.items() >= {
        **REPO, "status": "success", "file_path": "book", "line_start": 2, "line_end": 3,
        "original_file_bytes": len(body), "content_sha256": hashlib.sha256(body).hexdigest(),
        "content_truncated": False, "has_more": True, "next_line_start": 4, "redacted": True,
    }.items()
    assert result["lines"] == [
        {"line_number": 2, "text": "password=[REDACTED]"}, {"line_number": 3, "text": "三"},
    ]
    assert view(tmp_path, "book", line_end=1)["lines"][0]["text"] == "一"
    (tmp_path / "book").write_text("new", encoding="utf-8")
    assert view(tmp_path, "book", line_start=4, expected_content_sha256=result["content_sha256"])["error_code"] == "repository_file_changed"


def test_window_limits_and_long_final_line_are_reported(tmp_path):
    (tmp_path / "book").write_text("abc\n" * 205, encoding="utf-8")
    result = view(tmp_path, "book", line_end=300)
    assert (result["line_end"], result["next_line_start"], result["requested_line_end"]) == (200, 201, 300)
    assert result["content_truncated"]
    last = view(tmp_path, "book", line_start=201, expected_content_sha256=result["content_sha256"])
    assert (last["line_end"], last["eof"], last["content_truncated"]) == (205, True, False)
    (tmp_path / "book").write_bytes(("a" * 16382 + "一二").encode())
    long = view(tmp_path, "book")
    assert long["line_truncated"] and long["content_truncated"] and long["limit_reason"]
    assert long["lines"][0]["text"] == "a" * 16382
    assert long["next_line_start"] is None


@pytest.mark.parametrize("body,start", [(b"", 1), (b"\xef\xbb\xbf", 1), (b"one\n", 2)])
def test_empty_or_past_end_returns_no_range(tmp_path, body, start):
    (tmp_path / "f").write_bytes(body)
    result = view(tmp_path, "f", line_start=start)
    assert result["lines"] == []
    assert (result["line_start"], result["line_end"], result["next_line_start"]) == (None, None, None)
    assert result["eof"] and not result["has_more"] and not result["content_truncated"]


@pytest.mark.parametrize("args", [{"line_start": False}, {"line_start": 0}, {"line_end": "2"},
                                  {"line_start": 3, "line_end": 2}, {"expected_content_sha256": "bad"}])
def test_range_validation(tmp_path, args):
    (tmp_path / "f").touch()
    assert view(tmp_path, "f", **args)["error_code"] == "MCP_INVALID_ARGUMENTS"


def test_unsupported_targets_fail_without_partial_evidence(tmp_path):
    cases = {"binary": (b"one\n\x00x", "repository_file_binary"),
             "encoding": (b"one\n\xff", "repository_encoding_unsupported"),
             "big": (b"a" * (5 * 1024**2 + 1), "repository_file_too_large"),
             "key.txt": (b"-----BEGIN PRIVATE KEY-----\nexample\n", "repository_sensitive_path")}
    for path, (data, code) in cases.items():
        (tmp_path / path).write_bytes(data)
        result = view(tmp_path, path, line_end=1)
        assert result["error_code"] == code and "lines" not in result
    assert view(tmp_path, ".")["error_code"] == "repository_is_directory"
    assert view(tmp_path, "absent")["error_code"] == "repository_file_not_found"
    expired = call(tmp_path, "view_source_code", {"file_path": "absent"}, deadline_monotonic=time.monotonic()-1)
    assert expired["error_code"] == "repository_read_timeout"


@pytest.mark.parametrize("target", ["../outside", "/etc/passwd", r"..\outside", r"C:\f", "CON.txt", ".git/config",
                                    ".ENV", ".env.local", "secrets/value", "private.pem", "dir/id_ecdsa", "key.P12"])
def test_three_tools_share_path_boundary(tmp_path, target):
    for tool, args in [("view_source_code", {"file_path": target}), ("list_repository_files", {"path": target})]:
        result = call(tmp_path, tool, args)
        assert result["error_code"] in {"repository_path_invalid", "repository_sensitive_path"}
        assert str(tmp_path) not in str(result)


def test_directory_pagination_scoped_sorted_and_invalidated(tmp_path):
    for name in ("dir", "b", "secrets"):
        (tmp_path / name).mkdir()
    for name in [f"f{i:03}" for i in range(105)] + [".env", ".env.example", "private.key"]:
        (tmp_path / name).touch()
    (tmp_path / "dir" / "nested").touch()
    page = call(tmp_path, "list_repository_files", {})
    names = [row["name"] for row in page["entries"]]
    assert names[:4] == ["b", "dir", ".env.example", "f000"] and len(names) == 100
    assert page["has_more"] and page["entries"][0]["type"] == "directory"
    cursor = page["next_cursor"]
    second = call(tmp_path, "list_repository_files", {"cursor": cursor})
    assert not second["has_more"] and second["next_cursor"] is None
    assert names + [row["name"] for row in second["entries"]] == ["b", "dir", ".env.example"] + [f"f{i:03}" for i in range(105)]
    for path, identity in [("dir", {}), (".", {"resolved_commit": "b"*40}), (".", {"repository_id": "repo-b"})]:
        assert call(tmp_path, "list_repository_files", {"path": path, "cursor": cursor}, **identity)["error_code"] == "repository_cursor_invalid"
    (tmp_path / "f101").unlink()
    assert call(tmp_path, "list_repository_files", {"cursor": cursor})["error_code"] == "repository_cursor_invalid"


def test_search_real_sources_redacts_and_distinguishes_incomplete_coverage(tmp_path, monkeypatch):
    from app.services import codeagent_repository_reader as reader

    for name in ("a", "b", "secrets"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "main.rs").write_text("first\nNeedle password=value\n", encoding="utf-8")
    (tmp_path / ".env").write_text("needle", encoding="utf-8")
    result = call(tmp_path, "grep_search_pattern", {"pattern": "need.e"})
    assert result["scan_complete"] and not result["truncated"]
    assert {(m["file_path"], m["line_number"], m["text"]) for m in result["matches"]} == {
        ("a/main.rs", 2, "Needle password=[REDACTED]"), ("b/main.rs", 2, "Needle password=[REDACTED]")}
    assert call(tmp_path, "grep_search_pattern", {"pattern": "not present"})["scan_complete"]
    monkeypatch.setattr(reader, "MAX_SCAN_FILES", 1)
    partial = call(tmp_path, "grep_search_pattern", {"pattern": "not present"})
    assert partial["matches"] == [] and not partial["scan_complete"] and partial["truncated"] and partial["limit_reason"]


def test_change_during_read_discards_results(tmp_path, monkeypatch):
    (tmp_path / "f").write_bytes(b"original\n")
    original = os.read
    changed = False

    def read(fd, size):
        nonlocal changed
        data = original(fd, size)
        if data and not changed:
            changed = True
            (tmp_path / "f").write_bytes(b"changed-size\n")
        return data

    monkeypatch.setattr(os, "read", read)
    result = view(tmp_path, "f")
    assert result["error_code"] == "repository_file_changed" and "lines" not in result


def test_output_boundary_keeps_directory_cursor_after_repeated_truncation(tmp_path):
    from app.services.codeagent_mcp_tools import bound_mcp_result_payload

    for number in range(30):
        (tmp_path / (f"{number:02}-" + "x" * 80)).touch()
    page = call(tmp_path, "list_repository_files", {})
    first = bound_mcp_result_payload(page, max_bytes=3000)
    second = bound_mcp_result_payload(first, max_bytes=1800)
    assert second["repository_id"] == REPO["repository_id"] and second["has_more"]
    remaining = call(tmp_path, "list_repository_files", {"cursor": second["next_cursor"]})
    assert second["entries"] + remaining["entries"] == page["entries"]
    assert len(json.dumps(second, ensure_ascii=False, sort_keys=True).encode()) <= 1800


def test_output_boundary_keeps_line_cursor_and_public_limit_code(tmp_path):
    from app.services.codeagent_mcp_tools import bound_mcp_result_payload, safe_tool_observation

    (tmp_path / "f").write_text(("x" * 100 + "\n") * 20, encoding="utf-8")
    result = view(tmp_path, "f")
    bounded = bound_mcp_result_payload(result, max_bytes=1500)
    assert bounded["content_truncated"] and bounded["has_more"] and not bounded["eof"]
    assert bounded["next_line_start"] == bounded["lines"][-1]["line_number"] + 1
    assert safe_tool_observation(bounded)["limit_code"] == "observation_byte_limit"
    long = view(tmp_path, "f", line_end=1000)
    assert safe_tool_observation(long)["limit_code"] == long["limit_code"]


def test_zero_visible_lines_still_reports_bounded_repository_failure(tmp_path):
    from app.services.codeagent_mcp_tools import bound_mcp_result_payload

    (tmp_path / "f").write_text("x" * 10000, encoding="utf-8")
    result = bound_mcp_result_payload(view(tmp_path, "f"), max_bytes=1500)
    assert result.get("repository_id") == REPO["repository_id"]
    assert result.get("content_truncated") is True
    assert result.get("next_line_start") == 1
    assert result["lines"] and result["line_truncated"]
    assert 0 < len(result["lines"][0]["text"]) < 10000


def test_tiny_boundary_returns_explicit_repository_budget_failure(tmp_path):
    from app.services.codeagent_mcp_tools import bound_mcp_result_payload

    (tmp_path / "f").write_text("x" * 10000, encoding="utf-8")
    result = bound_mcp_result_payload(view(tmp_path, "f"), max_bytes=256)
    assert result["status"] == "failed" and result["error_code"] == "repository_output_budget"
    assert len(json.dumps(result, ensure_ascii=False, sort_keys=True).encode()) <= 256
