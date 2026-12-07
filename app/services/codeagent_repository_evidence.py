"""Verify repository citations against successful, visible source lines."""
import re
import json


def visible_repository_calls(messages, final_turn=False):
    calls = set()
    projected = list(messages[2:])
    if final_turn:
        for message in messages[2:]:
            if message.get("role") == "user":
                try:
                    wrapper = json.loads(message.get("content", ""))
                except (ValueError, TypeError):
                    continue
                if isinstance(wrapper, dict) and isinstance(wrapper.get("untrusted_execution_history"), list):
                    projected.extend(wrapper["untrusted_execution_history"])
    for message in projected:
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        try:
            observation = json.loads(message.get("content", ""))
        except (ValueError, TypeError):
            continue
        if (isinstance(observation, dict) and isinstance(observation.get("result"), dict)
                and observation["result"].get("repository_id")
                and isinstance(observation.get("tool_call_id"), str)):
            calls.add(observation["tool_call_id"])
    return calls

_CITATION = re.compile(r"(?<![\w/])([\w./-]+):([1-9]\d*)(?:[-–—]([1-9]\d*))?")
_CLAUSE = re.compile(r"[。！？；;，,\n]|\.\s+|\bbut\b|但是|但", re.I)
_UNREAD = re.compile(r"(?:尚未|还未|没有|未曾|未|无法|不能).{0,6}(?:读取|读完)|\b(?:not|never|unable to)\s+(?:yet\s+)?(?:read|view)", re.I)
_WHOLE = re.compile(r"(?:完整|全部)(?:地)?(?:读取|阅读)|(?:读完|通读)|\bread\s+(?:the\s+)?(?:whole|entire|complete)\b|\bfully\s+read\b", re.I)
_PATH = re.compile(r"(?<![\w/])([\w/-]+\.[\w.-]+)")
_LIMITATION = re.compile(
    r"(?:无法|未能|尚未|还未|没有|未)(?:成功)?(?:读取|获取|访问|查看)|"
    r"(?:读取|访问|下载|授权).{0,8}(?:失败|不可用|超时)|"
    r"请(?:先)?(?:提供|指定|确认|选择).{0,30}(?:仓库|路径|文件|版本)|"
    r"\b(?:cannot|unable to|could not|have not)\s+(?:read|access|retrieve)|"
    r"\bplease (?:provide|specify|confirm|choose)\b", re.I)


def repository_citation_errors(answer, observations, binding):
    visible = {}
    versions = set()
    hashes = {}
    complete_lines = {}
    endings = {}
    has_repository_evidence = False
    for item in observations:
        result = item.get("result", {})
        if (item.get("status") != "succeeded" or item.get("trust") == "blocked"
                or result.get("repository_id") != binding.repository_id
                or result.get("result_truncated")):
            continue
        if item.get("tool_name") in {"view_source_code", "grep_search_pattern", "list_repository_files"}:
            has_repository_evidence = True
        if item.get("tool_name") == "view_source_code" and result.get("content_sha256"):
            versions.add(result.get("resolved_commit"))
            path = result.get("file_path")
            hashes.setdefault(path, set()).add(result["content_sha256"])
            lines = {
                line["line_number"] for line in result.get("lines", [])
                if isinstance(line, dict) and type(line.get("line_number")) is int
            }
            visible.setdefault(path, set()).update(lines)
            if not result.get("line_truncated"):
                complete_lines.setdefault(path, set()).update(lines)
                if (result.get("eof") and not result.get("content_truncated")
                        and (lines or result.get("original_file_bytes") == 0)):
                    endings[path] = result.get("line_end") or 0
    errors = []
    if not has_repository_evidence and not _LIMITATION.search(answer):
        errors.append("REPOSITORY_EVIDENCE_REQUIRED")
    if (len(versions) > 1 or any(len(values) > 1 for values in hashes.values())
            or (binding.resolved_commit and versions - {binding.resolved_commit})):
        errors.append("REPOSITORY_VERSION_MISMATCH")
    for clause in _CLAUSE.split(answer):
        if _UNREAD.search(clause):
            continue
        for match in _CITATION.finditer(clause):
            path, start, end = match.groups()
            start, end = int(start), int(end or start)
            if end < start or end - start > 10000 or not set(range(start, end + 1)) <= visible.get(path, set()):
                errors.append("REPOSITORY_UNREAD_CITATION")
        if _WHOLE.search(clause):
            paths = set(_PATH.findall(clause)) or set(visible)
            if not paths or any(path not in endings or
                    len(complete_lines.get(path, set())) != endings[path] or
                    (endings[path] and (min(complete_lines[path]) != 1
                                       or max(complete_lines[path]) != endings[path]))
                    for path in paths):
                errors.append("REPOSITORY_INCOMPLETE_FILE")
    if any(visible.values()) and not _CITATION.search(answer):
        errors.append("REPOSITORY_CITATION_REQUIRED")
    if visible and binding.repository_url not in answer and binding.repository_url.rsplit("/", 2)[-2] + "/" + binding.repository_url.rsplit("/", 1)[-1] not in answer:
        errors.append("REPOSITORY_IDENTITY_REQUIRED")
    return list(dict.fromkeys(errors))
