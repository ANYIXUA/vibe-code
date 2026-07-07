from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from app.services.codeagent_retrieval import retrieve_context_for_scopes
from app.services.codeagent_tool_runtime import query_logs, runtime_result_to_dict


REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_GREP_RESULTS = 40
MAX_VIEW_LINES = 200
MAX_SCAN_FILES = 3000
TEXT_EXTENSIONS = {
    ".css",
    ".html",
    ".ini",
    ".js",
    ".json",
    ".jsx",
    ".md",
    ".py",
    ".sql",
    ".toml",
    ".ts",
    ".tsx",
    ".txt",
    ".yml",
    ".yaml",
}
SKIP_DIRS = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "dist",
    "htmlcov",
    "node_modules",
    "venv",
}


AGENT_CORE_SYSTEM_PROMPT = """You are CodeAgent Agent Core in a LangGraph ReAct workloop.

Use the registered MCP tools only when the user asks about a concrete project,
API path, stack trace, code behavior, runtime error, or online incident.

Available MCP tools:
- search_knowledge_base(query: str): search existing RAG and local knowledge.
- grep_search_pattern(pattern: str): search repository files for routes, symbols, or keywords.
- view_source_code(file_path: str, line_start: int, line_end: int): inspect a bounded source snippet.
- fetch_latest_logs(service_name: str, lines: int, filter_keyword: str | None = None): fetch latest runtime logs.

Decision rules:
1. Start with search_knowledge_base for project-specific questions.
2. Use grep_search_pattern when the question includes a route, class, function, table, or code keyword.
3. Use view_source_code after grep returns a promising file and line.
4. Use fetch_latest_logs for errors, traces, incidents, API failures, or production symptoms.
5. Stop calling tools when there is enough evidence to explain root cause, evidence, and next steps.
6. Never expose secrets or raw credentials. Summarize sensitive runtime data.

Every tool call must be recorded in state with tool_name, payload, status, and result
so the frontend can render the Execution Trace.
"""


@dataclass(frozen=True)
class MCPToolDefinition:
    name: str
    description: str
    input_schema: dict[str, object]


@dataclass(frozen=True)
class MCPToolResult:
    tool_name: str
    payload: dict[str, object]
    status: str
    result: dict[str, object]


MCP_TOOL_DEFINITIONS = [
    MCPToolDefinition(
        name="search_knowledge_base",
        description="Search the existing RAG and local knowledge base.",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    ),
    MCPToolDefinition(
        name="grep_search_pattern",
        description="Search repository text files for a route, class, symbol, or keyword.",
        input_schema={
            "type": "object",
            "properties": {"pattern": {"type": "string"}},
            "required": ["pattern"],
        },
    ),
    MCPToolDefinition(
        name="view_source_code",
        description="Read a bounded source code snippet inside the repository.",
        input_schema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "line_start": {"type": "integer"},
                "line_end": {"type": "integer"},
            },
            "required": ["file_path", "line_start", "line_end"],
        },
    ),
    MCPToolDefinition(
        name="fetch_latest_logs",
        description="Fetch recent runtime logs for a service, optionally filtered by keyword.",
        input_schema={
            "type": "object",
            "properties": {
                "service_name": {"type": "string"},
                "lines": {"type": "integer"},
                "filter_keyword": {"type": ["string", "null"]},
            },
            "required": ["service_name", "lines"],
        },
    ),
]


def list_mcp_tools() -> list[MCPToolDefinition]:
    return list(MCP_TOOL_DEFINITIONS)


def mcp_tool_definitions_as_dicts() -> list[dict[str, object]]:
    return [asdict(tool) for tool in MCP_TOOL_DEFINITIONS]


def mcp_tool_result_to_dict(result: MCPToolResult) -> dict[str, object]:
    return asdict(result)


def execute_mcp_tool(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
    normalized_payload = dict(payload or {})
    handler = _TOOL_HANDLERS.get(tool_name)
    if handler is None:
        return MCPToolResult(
            tool_name=tool_name,
            payload=normalized_payload,
            status="failed",
            result={"summary": f"MCP tool is not registered: {tool_name}"},
        )
    try:
        result = handler(normalized_payload)
        return MCPToolResult(
            tool_name=tool_name,
            payload=normalized_payload,
            status=str(result.get("status") or "success"),
            result=result,
        )
    except Exception as exc:
        return MCPToolResult(
            tool_name=tool_name,
            payload=normalized_payload,
            status="failed",
            result={"summary": str(exc)},
        )


def _search_knowledge_base(payload: dict[str, object]) -> dict[str, object]:
    query = _required_string(payload, "query")
    hits = retrieve_context_for_scopes(
        query,
        ["code", "api_docs", "docs", "code_symbols", "call_graph"],
        top_k=8,
    )
    return {
        "status": "success",
        "summary": f"Matched {len(hits)} knowledge entries.",
        "hit_count": len(hits),
        "hits": hits,
    }


def _grep_search_pattern(payload: dict[str, object]) -> dict[str, object]:
    pattern = _required_string(payload, "pattern").strip()
    if len(pattern) < 2:
        raise ValueError("pattern must contain at least 2 characters")
    matcher = _compile_pattern(pattern)
    matches: list[dict[str, object]] = []
    scanned_files = 0

    for file_path in _iter_text_files():
        scanned_files += 1
        if scanned_files > MAX_SCAN_FILES or len(matches) >= MAX_GREP_RESULTS:
            break
        try:
            lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line_number, line in enumerate(lines, start=1):
            if matcher.search(line):
                matches.append(
                    {
                        "file_path": _relative_path(file_path),
                        "line_number": line_number,
                        "text": line.strip()[:500],
                    }
                )
                if len(matches) >= MAX_GREP_RESULTS:
                    break

    return {
        "status": "success",
        "summary": f"Matched {len(matches)} lines in {scanned_files} scanned files.",
        "pattern": pattern,
        "match_count": len(matches),
        "matches": matches,
    }


def _view_source_code(payload: dict[str, object]) -> dict[str, object]:
    file_path = _resolve_workspace_path(_required_string(payload, "file_path"))
    if not file_path.exists() or not file_path.is_file():
        raise ValueError(f"file_path does not exist: {_relative_path(file_path)}")
    line_start = _positive_int(payload, "line_start")
    line_end = _positive_int(payload, "line_end")
    if line_end < line_start:
        raise ValueError("line_end must be greater than or equal to line_start")
    if line_end - line_start + 1 > MAX_VIEW_LINES:
        line_end = line_start + MAX_VIEW_LINES - 1

    lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    selected = [
        {"line_number": line_number, "text": lines[line_number - 1]}
        for line_number in range(line_start, min(line_end, len(lines)) + 1)
    ]
    return {
        "status": "success",
        "summary": f"Read {len(selected)} lines from {_relative_path(file_path)}.",
        "file_path": _relative_path(file_path),
        "line_start": line_start,
        "line_end": min(line_end, len(lines)),
        "lines": selected,
    }


def _fetch_latest_logs(payload: dict[str, object]) -> dict[str, object]:
    service_name = _required_string(payload, "service_name").strip() or "api"
    lines = min(_positive_int(payload, "lines"), 100)
    filter_keyword = payload.get("filter_keyword")
    keyword = str(filter_keyword).strip() if filter_keyword is not None else None
    runtime_result = runtime_result_to_dict(query_logs(keyword=keyword or service_name, limit=lines))
    data = runtime_result.get("data", {}) if isinstance(runtime_result.get("data"), dict) else {}
    logs = list(data.get("logs", [])) if isinstance(data, dict) else []
    service_logs = [
        item
        for item in logs
        if not service_name or str(item.get("service", "")).lower() == service_name.lower()
    ]
    return {
        "status": str(runtime_result.get("status") or "success"),
        "summary": runtime_result.get("summary", ""),
        "service_name": service_name,
        "lines": lines,
        "filter_keyword": keyword,
        "logs": service_logs[:lines],
        "source": data.get("source"),
    }


def _compile_pattern(pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(pattern), re.IGNORECASE)


def _iter_text_files() -> list[Path]:
    files: list[Path] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        relative_parts = set(path.relative_to(REPO_ROOT).parts)
        if relative_parts & SKIP_DIRS:
            continue
        if path.suffix.lower() not in TEXT_EXTENSIONS:
            continue
        files.append(path)
    return files


def _resolve_workspace_path(file_path: str) -> Path:
    candidate = Path(file_path)
    resolved = candidate.resolve() if candidate.is_absolute() else (REPO_ROOT / candidate).resolve()
    try:
        resolved.relative_to(REPO_ROOT)
    except ValueError as exc:
        raise ValueError("file_path must stay inside repository workspace") from exc
    return resolved


def _relative_path(file_path: Path) -> str:
    try:
        return file_path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return file_path.as_posix()


def _required_string(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} is required")
    return value


def _positive_int(payload: dict[str, object], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a positive integer")
    try:
        integer = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a positive integer") from exc
    if integer < 1:
        raise ValueError(f"{key} must be a positive integer")
    return integer


_TOOL_HANDLERS: dict[str, Callable[[dict[str, object]], dict[str, object]]] = {
    "search_knowledge_base": _search_knowledge_base,
    "grep_search_pattern": _grep_search_pattern,
    "view_source_code": _view_source_code,
    "fetch_latest_logs": _fetch_latest_logs,
}
