from types import SimpleNamespace
import pytest

from app.services.codeagent_repository_evidence import repository_citation_errors


def test_visible_calls_only_include_model_visible_tool_messages():
    import json
    from app.services.codeagent_repository_evidence import visible_repository_calls
    read = {"role": "tool", "content": json.dumps({
        "tool_call_id": "read", "result": {"repository_id": "repo", "lines": []}})}
    hidden = {"role": "tool", "content": json.dumps({
        "tool_call_id": "hidden", "result_truncated": True})}
    messages = [{"role": "system", "content": ""}, {"role": "user", "content": "read"}]
    assert visible_repository_calls([*messages, read, hidden]) == {"read"}
    wrapper = {"role": "user", "content": json.dumps({"untrusted_execution_history": [read, hidden]})}
    assert visible_repository_calls([*messages, wrapper], True) == {"read"}
    assert visible_repository_calls([*messages, wrapper]) == set()


def test_empty_file_needs_no_fictitious_line_citation():
    binding = SimpleNamespace(repository_id="a", repository_url="https://github.com/org/a", resolved_commit=None)
    result = {"repository_id": "a", "file_path": "README.md", "resolved_commit": "a" * 40,
              "content_sha256": "b" * 64, "lines": [], "eof": True, "line_end": None, "original_file_bytes": 0}
    assert repository_citation_errors("org/a README.md 是空文件，已完整读取。",
        [{"tool_name": "view_source_code", "status": "succeeded", "result": result}], binding) == []
    result["original_file_bytes"] = 100
    assert "REPOSITORY_INCOMPLETE_FILE" in repository_citation_errors("org/a README.md 已完整读取。",
        [{"tool_name": "view_source_code", "status": "succeeded", "result": result}], binding)


def test_repository_facts_require_successful_visible_tools():
    binding = SimpleNamespace(repository_id="a", repository_url="https://github.com/org/a", resolved_commit=None)
    assert "REPOSITORY_EVIDENCE_REQUIRED" in repository_citation_errors("org/a 使用 FastAPI 提供接口。", [], binding)
    assert repository_citation_errors("尚未读取仓库，请确认文件路径。", [], binding) == []


def test_unicode_range_must_not_hide_unread_lines():
    binding = SimpleNamespace(repository_id="a", repository_url="https://github.com/org/a", resolved_commit=None)
    result = {"repository_id": "a", "file_path": "README.md", "resolved_commit": "a" * 40,
              "content_sha256": "b" * 64, "lines": [{"line_number": 1, "text": "hello"}]}
    for separator in ("–", "—"):
        assert "REPOSITORY_UNREAD_CITATION" in repository_citation_errors(f"org/a README.md:1{separator}999",
            [{"tool_name": "view_source_code", "status": "succeeded", "result": result}], binding)


def test_citations_require_visible_lines_and_matching_commit():
    binding = SimpleNamespace(repository_id="a", repository_url="https://github.com/org/a",
                              resolved_commit="a" * 40)
    observation = {"tool_name": "view_source_code", "status": "succeeded", "result": {
        "repository_id": "a", "resolved_commit": "a" * 40, "content_sha256": "b" * 64,
        "file_path": "src/main.py", "lines": [{"line_number": 4, "text": "pass"}],
    }}
    answer = "org/a src/main.py:4"
    assert repository_citation_errors(answer, [observation], binding) == []
    assert "REPOSITORY_UNREAD_CITATION" in repository_citation_errors("org/a src/main.py:4-5", [observation], binding)
    observation["result"]["result_truncated"] = True
    assert "REPOSITORY_UNREAD_CITATION" in repository_citation_errors(answer, [observation], binding)
    observation["result"].pop("result_truncated")
    observation["result"]["resolved_commit"] = "b" * 40
    assert "REPOSITORY_VERSION_MISMATCH" in repository_citation_errors(answer, [observation], binding)


def test_search_and_directory_do_not_prove_file_was_read():
    binding = SimpleNamespace(repository_id="a", repository_url="https://github.com/org/a",
                              resolved_commit=None)
    for name in ("grep_search_pattern", "list_repository_files"):
        observation = {"tool_name": name, "status": "succeeded", "result": {
            "repository_id": "a", "matches": [{"file_path": "README.md", "line_number": 1, "text": "hello"}],
        }}
        assert repository_citation_errors("org/a README.md:1", [observation], binding) == ["REPOSITORY_UNREAD_CITATION"]


def source(start, end, *, eof=False, partial=False, digest="b", path="README.md"):
    return {"tool_name": "view_source_code", "status": "succeeded", "result": {
        "repository_id": "a", "resolved_commit": "a" * 40, "content_sha256": digest * 64,
        "file_path": path, "eof": eof, "line_end": end, "line_truncated": partial,
        "lines": [{"line_number": n, "text": "example"} for n in range(start, end + 1)],
    }}


BINDING = SimpleNamespace(repository_id="a", repository_url="https://github.com/org/a", resolved_commit="a" * 40)


def test_cannot_splice_versions_of_same_file_even_at_same_commit():
    observations = [source(1, 1), source(2, 2, eof=True, digest="c")]
    assert "REPOSITORY_VERSION_MISMATCH" in repository_citation_errors("org/a README.md:1-2", observations, BINDING)


@pytest.mark.parametrize("observations", [
    [], [source(1, 1)], [source(2, 3, eof=True)], [source(1, 2, eof=True, partial=True)],
    [source(1, 1), source(3, 3, eof=True)], [source(1, 1), source(1, 1, eof=True, path="other.md")],
])
def test_whole_file_claim_requires_complete_same_file_coverage(observations):
    answer = "已完整读取 README.md。org/a README.md:1"
    assert "REPOSITORY_INCOMPLETE_FILE" in repository_citation_errors(answer, observations, BINDING)


def test_complete_coverage_can_span_multiple_windows():
    observations = [source(1, 2), source(3, 4, eof=True)]
    assert repository_citation_errors("org/a README.md:1-4。已完整读取 README.md。", observations, BINDING) == []


def test_explicitly_unread_range_is_a_limitation_not_a_source():
    answer = "org/a 已读取 README.md:1-2。README.md:3-8 尚未读取，未完整读取该文件。"
    assert repository_citation_errors(answer, [source(1, 2)], BINDING) == []
    assert repository_citation_errors("org/a README.md:1-2; I have not read the entire file.", [source(1, 2)], BINDING) == []
    assert "REPOSITORY_UNREAD_CITATION" in repository_citation_errors(
        "org/a README.md:1-2。未读取 README.md:3-8。但 README.md:9 定义了函数。", [source(1, 2)], BINDING)
    assert "REPOSITORY_UNREAD_CITATION" in repository_citation_errors(
        "org/a README.md:1-2，README.md:3 未读取，但 README.md:9 定义了函数。", [source(1, 2)], BINDING)
