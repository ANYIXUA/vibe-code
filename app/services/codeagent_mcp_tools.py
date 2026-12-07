from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterator

from app.services.codeagent_evidence import EVIDENCE_CONTRACTS, EvidenceContract

from app.services.codeagent_code_index import build_call_graph, search_symbols
from app.services.codeagent_retrieval import retrieve_local_context_for_scopes
from app.services.codeagent_retrieval import search_api_docs, search_code, search_docs
from app.services.codeagent_sandbox_tools import execute_sandbox_tool
from app.services.codeagent_sandbox import CAPTURED_COMMAND_OUTPUT, SandboxExecutionContext
from app.services.deepresearch_retrieval import (
    ALLOWED_RETRIEVAL_SCOPES,
    resolve_retrieval_scopes,
    run_deepresearch_retrieval,
)
from app.services.codeagent_tool_runtime import (
    execute_readonly_sql,
    query_api_reference,
    query_error_code,
    query_logs,
    query_tickets,
    runtime_result_to_dict,
)
from app.services.codeagent_tools import list_tool_specs, sql_validation_to_dict, validate_readonly_sql
from app.services.codeagent_web_provider import WebSearchError, retrieve_web
from app.services.model_governance import model_call_context
from app.services.policy_availability import PolicyUnavailableError


REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_GREP_RESULTS = 40
MAX_VIEW_LINES = 200
MAX_SCAN_FILES = 3000
MAX_WEB_RESULTS = 8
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
    ".codeagent-attachments",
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
CODEAGENT_EXECUTION_CONTEXT_KEY = "__codeagent_execution_context"
REPOSITORY_TOOLS = frozenset({"list_repository_files", "view_source_code", "grep_search_pattern"})
CODEAGENT_MCP_DEADLINE_KEY = "__codeagent_mcp_deadline_monotonic"
GET_TOOL_RESULT = "get_tool_result"
ATTACHMENT_TOOLS = frozenset({"inspect_attachment_zip", "parse_attachment_file", "read_attachment_parts",
                             "read_attachment_file", "search_attachment_parts"})
MAX_ARCHIVED_TOOL_RESULT_BYTES = 1024 * 1024
SANDBOX_TOOL_NAMES = frozenset({"read_file", "git_diff", "apply_patch", "run_test", "run_build"})
DEADLINE_TOOL_NAMES = SANDBOX_TOOL_NAMES | {"deepresearch_retrieval"}


# 历史兼容常量；当前 dynamic-agent-v1 使用 app.prompts，不读取此处。
AGENT_CORE_SYSTEM_PROMPT = """You are CodeAgent Agent Core in a LangGraph ReAct workloop.

Use the registered MCP tools only when the user asks about a concrete project,
API path, stack trace, code behavior, runtime error, or online incident.

Available MCP tools:
- search_knowledge_base(query: str): search local-only repository and documentation knowledge.
- deepresearch_retrieval(user_query: str, retrieval_scopes: list[str] | omitted, ...): run the evidence quality retrieval gate; this is the only tool that may request external RAG.
- web_search_engine(query: str): search public web, GitHub, and StackOverflow technical knowledge.
- grep_search_pattern(pattern: str): search repository files for routes, symbols, or keywords.
- view_source_code(file_path: str, line_start: int, line_end: int): inspect a bounded source snippet.
- fetch_latest_logs(service_name: str, lines: int, filter_keyword: str | None = None): fetch latest runtime logs.
- search_code(query: str, top_k: int): search repository code snippets.
- api_doc_search(query: str, top_k: int): search local-only API references.
- code_symbol_search(query: str, top_k: int): search symbols and route handlers.
- call_graph_query(query: str, top_k: int, max_related: int): inspect local call graph edges.
- knowledge_search(query: str, top_k: int): search local-only docs and README knowledge.
- table_schema_search(table: str): search local-only schema references.
- coding_standard_search(query: str, top_k: int): search local-only coding standards.
- error_code_query(error_code: str): query local-only HTTP/runtime error-code knowledge.
- log_query(trace_id: str | None, keyword: str | None, api_path: str | None, limit: int): query logs.
- ticket_query(keyword: str, limit: int): query historical ticket samples.
- readonly_sql_query(sql: str, max_rows: int, human_confirmed: bool): validate and execute governed readonly SQL.
- read_file(file_path: str, ...): read a bounded non-sensitive file under /mnt/user-data or /mnt/skills.
- git_diff(file_path: str | None): inspect the /mnt/user-data diff without external diff drivers.
- apply_patch(file_path: str, old_text: str, new_text: str): replace text under writable /mnt/user-data.
- run_test(test_target: str): run one repository test target inside the isolated sandbox.
- run_build(profile: str): run a predefined build profile inside the isolated sandbox.

Decision rules:
1. External RAG may be requested only through deepresearch_retrieval. retrieval_scopes is optional: supply exact scopes when possible; the server deterministically infers them when omitted.
2. Legacy knowledge tools are local-only and must not be treated as an external RAG path.
3. Use grep_search_pattern when the question includes a route, class, function, table, or code keyword.
4. Use view_source_code after grep returns a promising file and line.
5. Use fetch_latest_logs for errors, traces, incidents, API failures, or production symptoms.
6. Use the governed project tools when they fit better than generic grep/log helpers.
7. Stop calling tools when there is enough evidence to explain root cause, evidence, and next steps.
8. Never expose secrets or raw credentials. Summarize sensitive runtime data.

Every tool call must be recorded in state with tool_name, payload, status, and result
so the frontend can render the Execution Trace.
"""


@dataclass(frozen=True)
class MCPToolDefinition:
    name: str
    description: str
    input_schema: dict[str, object]
    risk_tier: str = "T1"
    max_result_bytes: int = 65536
    side_effect: bool = False
    evidence_contract: EvidenceContract | None = None


@dataclass(frozen=True)
class MCPToolResult:
    tool_name: str
    payload: dict[str, object]
    status: str
    result: dict[str, object]
    archived_result: str | None = field(default=None, repr=False, compare=False)


# 把工具参数类型声明转换为 JSON Schema，并确定必填字段。
def _tool_spec_to_json_schema(input_schema: dict[str, object]) -> dict[str, object]:
    properties: dict[str, object] = {}
    required: list[str] = []
    for name, raw_type in input_schema.items():
        type_name = str(raw_type)
        properties[name] = {"type": _json_schema_type(type_name)}
        if "null" not in type_name and name not in {"top_k", "limit", "max_rows", "max_related", "human_confirmed"}:
            required.append(name)
    return {"type": "object", "properties": properties, "required": required}


# 将工具简写类型映射成 JSON Schema 类型，保留可空语义。
def _json_schema_type(type_name: str) -> str | list[str]:
    normalized = type_name.lower()
    if "null" in normalized:
        if "int" in normalized:
            return ["integer", "null"]
        if "bool" in normalized:
            return ["boolean", "null"]
        return ["string", "null"]
    if "int" in normalized:
        return "integer"
    if "bool" in normalized:
        return "boolean"
    if "object" in normalized:
        return "object"
    if "list" in normalized:
        return "array"
    return "string"


_RAW_MCP_TOOL_DEFINITIONS = [
    MCPToolDefinition(
        name="read_attachment_file", description="Read a bounded line window of the current attachment Markdown URI; evidence is supplied in refreshed attachment context.",
        input_schema={"properties": {"uri": {"type": "string", "maxLength": 160},
            "start_line": {"type": "integer", "minimum": 1},
            "max_lines": {"type": "integer", "minimum": 1, "maximum": 120}},
            "required": ["uri", "start_line"]},
    ),
    MCPToolDefinition(
        name="search_attachment_parts", description="Search current attachment text and read matching evidence with citation references in refreshed attachment context.",
        input_schema={"properties": {"query": {"type": "string", "minLength": 1, "maxLength": 800}},
                      "required": ["query"]},
    ),
    MCPToolDefinition(
        name="inspect_attachment_zip", description="Validate and prepare the current task's ZIP attachment.",
        input_schema={"properties": {}, "required": []},
    ),
    MCPToolDefinition(
        name="parse_attachment_file", description="Extract text from an entry of the current task's attachment.",
        input_schema={"properties": {"entry": {"type": "string", "pattern": "^(root|[0-9]{1,3})$"}},
                      "required": ["entry"]},
    ),
    MCPToolDefinition(
        name="read_attachment_parts", description="Read evidence by citation reference from the current attachment.",
        input_schema={"properties": {"refs": {"type": "array", "minItems": 1, "maxItems": 4,
            "uniqueItems": True, "items": {"type": "string", "pattern": "^F[0-9]{1,3}P[0-9]{1,4}$"}}},
                      "required": ["refs"]},
    ),
    MCPToolDefinition(
        name=GET_TOOL_RESULT,
        description=("Read the saved, sanitized result of an earlier call in this task. "
                     "Use the tool_call_id from the observation. Pass next_cursor to read the next page."),
        input_schema={
            "properties": {
                "tool_call_id": {"type": "string", "maxLength": 120},
                "cursor": {"type": "integer", "maximum": MAX_ARCHIVED_TOOL_RESULT_BYTES},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1024},
            },
            "required": ["tool_call_id"],
        },
    ),
    *[
        MCPToolDefinition(
            name=str(tool["name"]),
            description=str(tool["description"]),
            input_schema=_tool_spec_to_json_schema(dict(tool.get("input_schema", {}))),
        )
        for tool in list_tool_specs()
    ],
    MCPToolDefinition(
        name="search_knowledge_base",
        description="Search the local-only repository and documentation knowledge base; never calls external RAG.",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    ),
    MCPToolDefinition(
        name="deepresearch_retrieval",
        description=(
            "Run the CodeAgent DeepResearch retrieval gate and return evidence quality. "
            "This is the only external RAG path. retrieval_scopes is optional and is "
            "deterministically inferred when omitted; exact declared scopes are preferred. "
            "Use the explicit web scope for public web evidence."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "user_query": {"type": "string"},
                "intent": {"type": ["string", "null"]},
                "normalized_query": {"type": ["string", "null"]},
                "retrieval_scopes": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": sorted(ALLOWED_RETRIEVAL_SCOPES),
                    },
                },
                "task_plan": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["user_query"],
        },
    ),
    MCPToolDefinition(
        name="web_search_engine",
        description="Search public web, GitHub, and StackOverflow for technical solutions.",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    ),
    MCPToolDefinition(
        name="list_repository_files",
        description="List direct children of a directory in the task's bound repository, directories first.",
        input_schema={"type": "object", "properties": {
            "path": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            "cursor": {"type": "string"},
        }},
    ),
    MCPToolDefinition(
        name="grep_search_pattern",
        description=(
            "Search repository text files for a route, class, symbol, or keyword. "
            "`pattern` is a regular expression; when the request supplies an exact "
            "pattern, send it unchanged."
        ),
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
                "expected_content_sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
            },
            "required": ["file_path"],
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
    MCPToolDefinition(
        name="read_file",
        description="Read bounded text under /mnt/user-data or read-only /mnt/skills.",
        input_schema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "line_start": {"type": "integer"},
                "line_end": {"type": "integer"},
            },
            "required": ["file_path"],
        },
    ),
    MCPToolDefinition(
        name="git_diff",
        description="Inspect a bounded git diff without hooks, textconv, or external diff drivers.",
        input_schema={
            "type": "object",
            "properties": {"file_path": {"type": ["string", "null"]}},
            "required": [],
        },
    ),
    MCPToolDefinition(
        name="apply_patch",
        description="Replace one exact text occurrence under writable /mnt/user-data.",
        input_schema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string", "minLength": 0},
            },
            "required": ["file_path", "old_text", "new_text"],
        },
    ),
    MCPToolDefinition(
        name="run_test",
        description="Run one validated pytest target in the credential-free networkless sandbox.",
        input_schema={
            "type": "object",
            "properties": {"test_target": {"type": "string"}},
            "required": ["test_target"],
        },
    ),
    MCPToolDefinition(
        name="run_build",
        description="Run a predefined build profile in the credential-free networkless sandbox.",
        input_schema={
            "type": "object",
            "properties": {
                "profile": {"type": "string", "enum": ["python_compile", "console"]}
            },
            "required": ["profile"],
        },
    ),
]


T2_TOOLS = {"web_search_engine", "fetch_latest_logs", "log_query", "ticket_query"}
T3_TOOLS = {"readonly_sql_query", "apply_patch", "run_test", "run_build"}
SENSITIVE_TOOLS = frozenset(
    {"apply_patch", "run_test", "run_build", "readonly_sql_query"}
)
_STRING_MAX_LENGTHS = {
    "sql": 5000,
    "query": 4000,
    "user_query": 4000,
    "normalized_query": 4000,
    "pattern": 1000,
    "file_path": 500,
    "old_text": 20000,
    "new_text": 20000,
    "test_target": 500,
    "profile": 50,
    "api_path": 500,
    "trace_id": 200,
    "keyword": 500,
    "service_name": 120,
    "filter_keyword": 500,
    "error_code": 50,
    "table": 200,
}
_INTEGER_BOUNDS = {
    "top_k": (1, 50),
    "limit": (1, 100),
    "max_rows": (1, 500),
    "max_related": (1, 50),
    "lines": (1, 1000),
    "line_start": (1, 1_000_000),
    "line_end": (1, 1_000_000),
}


# 为字符串、数组和整数参数补充长度、数量及取值上限。
def _strict_property_schema(name: str, raw_schema: dict[str, object]) -> dict[str, object]:
    schema = dict(raw_schema)
    raw_type = schema.get("type")
    types = raw_type if isinstance(raw_type, list) else [raw_type]
    if "string" in types:
        schema.setdefault("minLength", 1)
        schema.setdefault("maxLength", _STRING_MAX_LENGTHS.get(name, 4000))
    if "array" in types:
        schema.setdefault("maxItems", 100)
        items = schema.get("items")
        if isinstance(items, dict):
            strict_items = dict(items)
            item_type = strict_items.get("type")
            if item_type == "string" or (isinstance(item_type, list) and "string" in item_type):
                strict_items.setdefault("maxLength", 4000)
            schema["items"] = strict_items
    if "integer" in types:
        minimum, maximum = _INTEGER_BOUNDS.get(name, (0, 1_000_000))
        schema.setdefault("minimum", minimum)
        schema.setdefault("maximum", maximum)
    return schema


# 收紧工具对象参数结构，禁止未声明的额外属性。
def _strict_object_schema(raw_schema: dict[str, object]) -> dict[str, object]:
    schema = dict(raw_schema)
    raw_properties = schema.get("properties")
    properties = raw_properties if isinstance(raw_properties, dict) else {}
    schema["type"] = "object"
    schema["properties"] = {
        str(name): _strict_property_schema(str(name), value)
        for name, value in properties.items()
        if isinstance(value, dict)
    }
    schema["required"] = list(schema.get("required") or [])
    schema["additionalProperties"] = False
    return schema


# 根据工具名单判定风险等级，供结果限长和治理策略使用。
def _risk_tier(tool_name: str) -> str:
    if tool_name in T3_TOOLS:
        return "T3"
    if tool_name in T2_TOOLS:
        return "T2"
    return "T1"


# 结构化字面量参数按请求原样传递。这是所有工具共享的参数保真契约，不指向任何具体案例。
_LITERAL_ARGUMENT_CONTRACTS: dict[tuple[str, str], str] = {
    ("grep_search_pattern", "pattern"): (
        "Exact regular expression from the request. Copy it character for character, "
        "keeping backslash escapes; do not unescape, simplify or rewrite it."
    ),
    ("error_code_query", "error_code"): (
        "Exact error code from the request. Pass the bare code (the HTTP status digits "
        "when a status was given), not a symbolic constant name."
    ),
    ("view_source_code", "file_path"): (
        "Repository path exactly as written in the request or returned by a search; do not rewrite it."
    ),
    ("log_query", "trace_id"): (
        "Trace identifier exactly as written in the request; do not reformat it."
    ),
}


# 为已声明的结构化字面量参数补充原样传递说明；未声明的工具和参数不受影响。
def _apply_literal_argument_contracts(tool: MCPToolDefinition) -> MCPToolDefinition:
    properties = tool.input_schema.get("properties")
    if not isinstance(properties, dict):
        return tool
    updated = dict(properties)
    changed = False
    for (tool_name, argument), description in _LITERAL_ARGUMENT_CONTRACTS.items():
        if tool_name != tool.name or argument not in updated:
            continue
        schema = updated[argument]
        if not isinstance(schema, dict) or str(schema.get("description") or "").strip():
            continue
        updated[argument] = {**schema, "description": description}
        changed = True
    if not changed:
        return tool
    return replace(tool, input_schema={**tool.input_schema, "properties": updated})


MCP_TOOL_DEFINITIONS = [
    _apply_literal_argument_contracts(MCPToolDefinition(
        name=tool.name,
        description=tool.description,
        input_schema=_strict_object_schema(tool.input_schema),
        risk_tier=_risk_tier(tool.name),
        side_effect=tool.name in {"apply_patch", "run_test", "run_build"},
        max_result_bytes={"T1": 65536, "T2": 32768, "T3": 16384}[_risk_tier(tool.name)],
        evidence_contract=tool.evidence_contract or EVIDENCE_CONTRACTS.get(tool.name),
    ))
    for tool in _RAW_MCP_TOOL_DEFINITIONS
]


# 返回注册工具定义的副本，供 MCP 服务发布能力。
def list_mcp_tools(*, include_attachment_tools: bool = False) -> list[MCPToolDefinition]:
    return [tool for tool in MCP_TOOL_DEFINITIONS if include_attachment_tools or tool.name not in ATTACHMENT_TOOLS]


# 按名称查找工具定义，未知工具返回空值。
def get_mcp_tool_definition(tool_name: str) -> MCPToolDefinition | None:
    return next((tool for tool in MCP_TOOL_DEFINITIONS if tool.name == tool_name), None)


# 将工具定义序列化为可传输的字典列表。
def mcp_tool_definitions_as_dicts(
    *, include_attachment_tools: bool = False, include_public_web: bool = True,
) -> list[dict[str, object]]:
    # 证据契约仅由本地运行时使用，不让模型或远端工具声明自己的进展。
    definitions = []
    for tool in list_mcp_tools(include_attachment_tools=include_attachment_tools):
        if not include_public_web and tool.name == "web_search_engine":
            continue
        definition = asdict(tool)
        definition.pop("evidence_contract")
        if not include_public_web and tool.name == "deepresearch_retrieval":
            definition["description"] = (
                "Retrieve repository or knowledge-base evidence with DeepResearch. "
                "If retrieval_scopes is omitted, the server infers it from the query."
            )
            items = definition["input_schema"]["properties"]["retrieval_scopes"]["items"]
            items["enum"] = sorted(ALLOWED_RETRIEVAL_SCOPES - {"web"})
        definitions.append(definition)
    return definitions


# 将统一工具响应转换成字典，交给 MCP 传输层输出。
def mcp_tool_result_to_dict(result: MCPToolResult, *, include_archive: bool = False) -> dict[str, object]:
    payload = {"tool_name": result.tool_name, "payload": result.payload,
               "status": result.status, "result": result.result}
    if include_archive and result.archived_result is not None:
        payload["archived_result"] = result.archived_result
    return payload


SENSITIVE_RESULT_KEYS = {
    "access_token",
    "api_key",
    "apikey",
    "authorization",
    "client_secret",
    "credential",
    "password",
    "secret",
    "token",
}
SENSITIVE_TEXT_PATTERNS = (
    re.compile(r"(?i)\b(authorization\s*[:=]\s*(?:bearer\s+)?)([^\s,;]+)"),
    re.compile(
        r"(?i)\b((?:api[_-]?key|access[_-]?token|client[_-]?secret|credential|password|secret|token)"
        r"\s*[:=]\s*)([^\s,;]+)"
    ),
)


# 统一结果键的大小写和分隔符，便于识别敏感字段。
def normalize_result_key(key: object) -> str:
    return str(key).strip().casefold().replace("-", "_")


# 检查结果键是否属于令牌、密码或凭据等敏感字段。
def is_sensitive_result_key(key: object) -> bool:
    normalized = normalize_result_key(key)
    return normalized in SENSITIVE_RESULT_KEYS or normalized.endswith(
        ("_api_key", "_credential", "_password", "_secret", "_token")
    )


# 遮盖文本中以授权头或键值形式出现的敏感信息。
def _redact_sensitive_text(value: str) -> str:
    redacted = value
    for pattern in SENSITIVE_TEXT_PATTERNS:
        redacted = pattern.sub(lambda match: match.group(1) + "[REDACTED]", redacted)
    return redacted


# 递归清理对象、列表和文本中的敏感字段与凭据内容。
def redact_sensitive_data(value: object) -> object:
    if isinstance(value, dict):
        return {
            str(key): (
                "[REDACTED]"
                if is_sensitive_result_key(key)
                else redact_sensitive_data(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_sensitive_data(item) for item in value]
    if isinstance(value, tuple):
        return [redact_sensitive_data(item) for item in value]
    if isinstance(value, str):
        return _redact_sensitive_text(value)
    return value


def safe_tool_observation(observation: dict[str, object]) -> dict[str, object]:
    observation = _repository_public_limits(observation)
    private_texts = _private_observation_texts(observation)
    projected = _safe_observation_value(observation)
    assert isinstance(projected, dict)
    redacted = redact_sensitive_data(projected)
    assert isinstance(redacted, dict)
    safe = _redact_private_observation_texts(redacted, private_texts)
    assert isinstance(safe, dict)
    return safe


def _repository_public_limits(value, repository=False):
    if isinstance(value, list):
        return [_repository_public_limits(item, repository) for item in value]
    if not isinstance(value, dict):
        return value
    repository = repository or bool(value.get("repository_id"))
    public_codes = {"line_limit", "byte_limit", "long_line_partial_no_byte_continuation",
                    "file_limit", "match_limit", "files_skipped", "repository_read_timeout",
                    "repository_directory_unavailable", "repository_submodule_unavailable",
                    "repository_lfs_unavailable", "repository_archive_content_unavailable",
                    "observation_byte_limit"}
    return {key: _repository_public_limits(item, repository) for key, item in value.items()
            if not (repository and key == "limit_reason" and isinstance(item, str)
                    and item in public_codes)}


def archive_tool_result(payload: dict[str, object]) -> str | None:
    # 先过滤整个结果，再分页，避免私有文本跨分页边界泄漏。
    try:
        safe = safe_tool_observation(payload)
        if safe.get("result_truncated") is True and not safe.keys() - {
            "result_truncated", "status", "summary", "original_bytes", "item_count", "pagination_ref",
        }:
            return None  # 上游只留下截断摘要，已无正文可保存。
        encoded = json.dumps(safe, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return encoded if len(encoded.encode("utf-8")) <= MAX_ARCHIVED_TOOL_RESULT_BYTES else None
    except (TypeError, ValueError, RecursionError):
        return None


def validate_tool_result_archive(encoded: object) -> str | None:
    if not isinstance(encoded, str) or len(encoded) > MAX_ARCHIVED_TOOL_RESULT_BYTES:
        return None
    try:
        payload = json.loads(encoded)
    except (ValueError, RecursionError):
        return None
    return archive_tool_result(payload) if isinstance(payload, dict) else None

# 递归筛选公开观察值，过滤私有字段及其敏感内容。
def _safe_observation_value(value: object) -> object:
    if isinstance(value, dict):
        return {
            str(key): _safe_observation_value(item)
            for key, item in value.items()
            if not _private_observation_key(key)
        }
    if isinstance(value, list):
        return [_safe_observation_value(item) for item in value]
    if isinstance(value, tuple):
        return [_safe_observation_value(item) for item in value]
    return value

# 识别工具观察中不得公开的内部字段名称。
def _private_observation_key(key: object) -> bool:
    normalized = normalize_result_key(key)
    return (
        _reason_observation_key(normalized)
        or normalized in {"raw", "response_body"}
        or normalized.startswith("raw_")
    )

# 识别原因或推理相关字段，以便采用受限的公开方式。
def _reason_observation_key(key: object) -> bool:
    normalized = normalize_result_key(key)
    return normalized == "reason" or normalized.endswith("_reason")

# 收集私有字段中的文本，防止同一内容从其他字段间接泄露。
def _private_observation_texts(value: object) -> tuple[str, ...]:
    texts: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if _private_observation_key(key) or is_sensitive_result_key(key):
                texts.extend(_nonempty_string_values(item))
            texts.extend(_private_observation_texts(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            texts.extend(_private_observation_texts(item))
    return tuple(dict.fromkeys(texts))

# 递归提取非空字符串，供敏感内容比对和替换使用。
def _nonempty_string_values(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, dict):
        return [
            text
            for item in value.values()
            for text in _nonempty_string_values(item)
        ]
    if isinstance(value, (list, tuple)):
        return [
            text
            for item in value
            for text in _nonempty_string_values(item)
        ]
    return []

# 递归清理已识别的私有文本，避免公开结果复述隐藏内容。
def _redact_private_observation_texts(
    value: object,
    private_texts: tuple[str, ...],
) -> object:
    if isinstance(value, dict):
        return {
            str(key): _redact_private_observation_texts(item, private_texts)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _redact_private_observation_texts(item, private_texts)
            for item in value
        ]
    if isinstance(value, str):
        safe = value
        for private_text in private_texts:
            safe = safe.replace(private_text, "[REDACTED]")
        return safe
    return value


# 先脱敏再限制结果字节数，超限时返回带摘要哈希的截断信息。
def bound_mcp_result_payload(
    payload: dict[str, object],
    *,
    max_bytes: int,
) -> dict[str, object]:
    if max_bytes < 256:
        raise ValueError("MCP result boundary must be at least 256 bytes.")
    redacted = redact_sensitive_data(payload)
    assert isinstance(redacted, dict)
    encoded = json.dumps(redacted, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    if len(encoded) <= max_bytes:
        return redacted
    if redacted.get("repository_id"):
        bounded = dict(redacted)
        for key in ("lines", "entries", "matches"):
            if not isinstance(bounded.get(key), list):
                continue
            original = bounded[key]
            bounded[key] = list(original)
            removed = 0
            while bounded[key] and len(json.dumps(bounded, ensure_ascii=False, sort_keys=True).encode("utf-8")) > max_bytes:
                if key == "lines" and len(bounded[key]) == 1:
                    line = dict(bounded[key][0])
                    text = line.get("text", "")
                    bounded.update(content_truncated=True, line_truncated=True, has_more=True, eof=False,
                        next_line_start=line["line_number"],
                        limit_code="long_line_partial_no_byte_continuation",
                        summary="The visible line is incomplete. Line-based continuation cannot recover its remaining bytes.")
                    bounded[key] = [line]
                    low, high = 0, len(text)
                    while low < high:
                        middle = (low + high + 1) // 2
                        line["text"] = text[:middle]
                        if len(json.dumps(bounded, ensure_ascii=False, sort_keys=True).encode("utf-8")) <= max_bytes:
                            low = middle
                        else:
                            high = middle - 1
                    line["text"] = text[:low]
                    if low:
                        return bounded
                    break
                bounded[key].pop()
                removed += 1
                bounded["content_truncated"] = True
                bounded["limit_code"] = "observation_byte_limit"
                bounded["summary"] = "Returned a partial repository result within the observation byte limit."
                if key == "lines":
                    bounded["line_start"] = bounded[key][0]["line_number"] if bounded[key] else None
                    bounded["line_end"] = bounded[key][-1]["line_number"] if bounded[key] else None
                    bounded["next_line_start"] = (bounded["line_end"] + 1 if bounded[key]
                                                  else redacted.get("requested_line_start", 1))
                    bounded["has_more"] = True
                    bounded["eof"] = False
                elif key == "entries":
                    cursor = redacted.get("next_cursor") or redacted.get("page_end_cursor")
                    if isinstance(cursor, str) and "." in cursor:
                        index, fingerprint = cursor.split(".", 1)
                        bounded["next_cursor"] = f"{int(index) - removed}.{fingerprint}"
                        bounded["page_end_cursor"] = bounded["next_cursor"]
                    else:
                        # A fresh page is required when its terminal cursor was absent.
                        bounded["next_cursor"] = None
                    bounded["has_more"] = True
                else:
                    bounded["scan_complete"] = False
                    bounded["truncated"] = True
                    bounded["match_count"] = len(bounded[key])
            if bounded[key] and len(json.dumps(bounded, ensure_ascii=False, sort_keys=True).encode("utf-8")) <= max_bytes:
                return bounded
        failure = {"status": "failed", "error_code": "repository_output_budget",
                   "content_truncated": True, "summary": "Repository output exceeds the response budget."}
        identity = {name: redacted[name] for name in ("repository_id", "resolved_commit") if name in redacted}
        if len(json.dumps({**failure, **identity}, ensure_ascii=False, sort_keys=True).encode("utf-8")) <= max_bytes:
            failure.update(identity)
        return failure
    # 截断摘要也走公开投影，避免原本与私有字段一起过滤的正文在裁剪后泄漏。
    redacted = safe_tool_observation(payload)
    encoded = json.dumps(redacted, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    if len(encoded) <= max_bytes:
        return redacted
    items = redacted.get("items") or redacted.get("results") or redacted.get("data")
    item_count = len(items) if isinstance(items, (list, dict)) else 0
    source_summary = str(
        redacted.get("summary") or "MCP result exceeded the response boundary."
    )[:500]
    bounded: dict[str, object] = {
        "status": str(redacted.get("status") or "success"),
        "summary": "",
        "result_truncated": True,
        "original_bytes": len(encoded),
        "item_count": item_count,
        "pagination_ref": "sha256:" + hashlib.sha256(encoded).hexdigest(),
    }
    low = 0
    high = len(source_summary)
    while low < high:
        midpoint = (low + high + 1) // 2
        bounded["summary"] = source_summary[:midpoint]
        candidate = json.dumps(
            bounded,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
        if len(candidate) <= max_bytes:
            low = midpoint
        else:
            high = midpoint - 1
    bounded["summary"] = source_summary[:low]
    return bounded


# 分离可信内部上下文后分派工具调用，并统一参数错误和失败响应。
def execute_mcp_tool(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
    """MCP server 内部唯一的工具分发入口，集中处理参数、状态和异常形态。"""
    normalized_payload = dict(payload or {})
    internal_context = normalized_payload.pop(CODEAGENT_EXECUTION_CONTEXT_KEY, None)
    internal_deadline = normalized_payload.pop(CODEAGENT_MCP_DEADLINE_KEY, None)
    if tool_name in REPOSITORY_TOOLS and internal_context is None:
        from app.services.model_governance import current_model_context
        from app.core.runtime import get_runtime
        from app.db.models import CodeAgentTask
        task_id = current_model_context().task_id
        if task_id:
            with get_runtime().session_factory() as db:
                task = db.get(CodeAgentTask, task_id)
                if task is not None and task.repository_reading:
                    internal_context = {}
    if tool_name in REPOSITORY_TOOLS and (internal_context is not None or tool_name == "list_repository_files"):
        from app.services.codeagent_repository_execution import execute_bound_read
        result = execute_bound_read(tool_name, normalized_payload, internal_context)
        return MCPToolResult(tool_name, normalized_payload, result["status"], result)
    if tool_name in SANDBOX_TOOL_NAMES:
        if internal_context is None:
            return MCPToolResult(
                tool_name=tool_name,
                payload=normalized_payload,
                status="failed",
                result={
                    "status": "failed",
                    "summary": "Sandbox tool requires trusted task context.",
                    "error_code": "sandbox_context_missing",
                },
            )
        try:
            context = _parse_sandbox_execution_context(internal_context)
            deadline_monotonic = None
            if internal_deadline is not None:
                deadline_monotonic = float(internal_deadline)
                if not math.isfinite(deadline_monotonic) or deadline_monotonic <= 0:
                    raise ValueError("Sandbox MCP deadline is invalid.")
            # 可信上下文与单调时钟截止时间已校验，交由沙盒统一处理资源和路径边界。
            result = execute_sandbox_tool(
                tool_name,
                normalized_payload,
                context,
                deadline_monotonic=deadline_monotonic,
            )
        except (TypeError, ValueError) as exc:
            return MCPToolResult(
                tool_name=tool_name,
                payload=normalized_payload,
                status="failed",
                result={
                    "status": "failed",
                    "summary": str(exc),
                    "error_code": "sandbox_context_invalid",
                },
            )
        captured_output = result.pop(CAPTURED_COMMAND_OUTPUT, None)
        archive = None
        if captured_output is not None:
            stdout, stderr = captured_output
            captured_result = {**result, "stdout": stdout, "stderr": stderr,
                               "output_truncated": False, "truncation_mode": None}
            if tool_name == "git_diff":
                captured_result.pop("diff", None)  # diff 正文已保存在 stdout。
            archive = archive_tool_result(captured_result)
        return MCPToolResult(
            tool_name=tool_name,
            payload=normalized_payload,
            status=str(result.get("status") or "success"),
            result=result,
            archived_result=archive,
        )
    handler = _TOOL_HANDLERS.get(tool_name)
    if handler is None:
        return MCPToolResult(
            tool_name=tool_name,
            payload=normalized_payload,
            status="failed",
            result={"summary": f"MCP tool is not registered: {tool_name}"},
        )
    try:
        if tool_name == "deepresearch_retrieval" and internal_deadline is not None:
            if (type(internal_deadline) not in (int, float)
                    or not math.isfinite(internal_deadline) or internal_deadline <= 0):
                raise ValueError("Invalid research MCP deadline.")
            import time
            with model_call_context(deadline_seconds=max(0, internal_deadline - time.monotonic())):
                result = handler(normalized_payload)
        else:
            result = handler(normalized_payload)
        return MCPToolResult(
            tool_name=tool_name,
            payload=normalized_payload,
            status=str(result.get("status") or "success"),
            result=result,
        )
    except PolicyUnavailableError:
        return MCPToolResult(
            tool_name=tool_name,
            payload=normalized_payload,
            status="failed",
            result={
                "status": "failed",
                "summary": "Required tool authorization policy is unavailable.",
                "error_code": "POLICY_UNAVAILABLE",
            },
        )
    except ValueError as exc:
        return MCPToolResult(
            tool_name=tool_name,
            payload=normalized_payload,
            status="failed",
            result={
                "status": "failed",
                "summary": str(exc),
                "error_code": "MCP_INVALID_ARGUMENTS",
            },
        )
    except Exception as exc:
        return MCPToolResult(
            tool_name=tool_name,
            payload=normalized_payload,
            status="failed",
            result={"summary": str(exc)},
        )


# 严格校验任务、父任务、绑定和租户字段，构造沙盒执行上下文。
def _parse_sandbox_execution_context(value: object) -> SandboxExecutionContext:
    if not isinstance(value, dict):
        raise ValueError("Sandbox task context must be an object.")
    allowed = {"task_id", "parent_task_id", "sandbox_binding_id", "tenant_id"}
    if set(value) != allowed:
        raise ValueError("Sandbox task context has invalid fields.")
    task_id = value.get("task_id")
    parent_task_id = value.get("parent_task_id")
    binding_id = value.get("sandbox_binding_id")
    tenant_id = value.get("tenant_id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("Sandbox task context has an invalid task id.")
    if parent_task_id is not None and (
        not isinstance(parent_task_id, str) or not parent_task_id.strip()
    ):
        raise ValueError("Sandbox task context has an invalid parent task id.")
    if not isinstance(binding_id, str) or not binding_id.strip():
        raise ValueError("Sandbox task context has an invalid binding id.")
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("Sandbox task context has an invalid tenant id.")
    return SandboxExecutionContext(
        task_id=task_id,
        parent_task_id=parent_task_id,
        sandbox_binding_id=binding_id,
        tenant_id=tenant_id,
    )


# 在本地代码与文档范围内检索，返回带引用的知识命中。
def _search_knowledge_base(payload: dict[str, object]) -> dict[str, object]:
    query = _required_string(payload, "query")
    hits = retrieve_local_context_for_scopes(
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


# 运行多轮证据检索门禁，并根据 RAG 可用性补充降级摘要。
def _deepresearch_retrieval(payload: dict[str, object]) -> dict[str, object]:
    # DeepResearch 返回证据质量字段，供规划器判断是否允许生成最终答案。
    query = _required_string(payload, "user_query")
    intent = _optional_string(payload, "intent")
    normalized_query = _optional_string(payload, "normalized_query")
    scopes = resolve_retrieval_scopes(query, intent, _string_list(payload, "retrieval_scopes"))
    task_plan = _string_list(payload, "task_plan")
    try:
        result = run_deepresearch_retrieval(user_query=query, intent=intent,
            normalized_query=normalized_query, retrieval_scopes=scopes, task_plan=task_plan)
    except TimeoutError:
        return {"status": "failed", "error_code": "mcp_call_timeout",
                "summary": "DeepResearch execution deadline exceeded."}
    except PolicyUnavailableError:
        raise
    except Exception:
        # 参数校验已经完成；子图/索引内部异常不能误报为模型参数错误或证据不足。
        return {"status": "failed", "error_code": "deepresearch_execution_failed",
                "summary": "DeepResearch retrieval execution failed."}
    status = str(result.get("rag_status") or "not_applicable")
    if status in {"unavailable", "disabled", "bad_response"}:
        if result.get("fallback_strategy") == "local_keyword":
            result["summary"] = "RAG unavailable; local keyword fallback used."
        else:
            result["summary"] = "RAG unavailable; fail-closed with no local knowledge fallback."
    elif status == "degraded":
        result["summary"] = "RAG vector or rerank stage degraded."
    else:
        result["summary"] = "DeepResearch retrieval completed."
    if result.get("web_status") in {"unavailable", "disabled", "bad_response"}:
        result["summary"] += " Public web retrieval was unavailable."
    return result


# 检索公共网页并规范化来源、摘要与相关度分数。
def _web_search_engine(payload: dict[str, object]) -> dict[str, object]:
    query = _required_string(payload, "query")
    try:
        raw_results = retrieve_web(query, top_k=MAX_WEB_RESULTS)
    except WebSearchError as exc:
        return {"status": "failed", "error_code": "web_search_unavailable", "web_status": exc.status,
                "summary": "公开网页检索暂不可用。"}
    results: list[dict[str, object]] = []
    for item in raw_results[:MAX_WEB_RESULTS]:
        normalized = {
            "title": str(item.get("title") or "").strip(),
            "url": str(item.get("citation") or "").strip(),
            "snippet": str(item.get("content") or "").strip(),
        }
        if not normalized["title"] and not normalized["snippet"]:
            continue
        normalized["source"] = _web_result_source(str(normalized["url"]))
        normalized["score"] = _web_result_score(query, normalized)
        results.append(normalized)
    max_score = round(max((float(item.get("score") or 0.0) for item in results), default=0.0), 4)
    return {
        "status": "success",
        "summary": f"Found {len(results)} public web result(s); max_score={max_score:.2f}.",
        "query": query,
        "result_count": len(results),
        "max_score": max_score,
        "results": results,
    }


def _web_result_source(url: str) -> str:
    normalized = url.lower()
    if "github.com" in normalized:
        return "github"
    if "stackoverflow.com" in normalized or "stackexchange.com" in normalized:
        return "stackoverflow"
    return "web"


# 结合查询词覆盖、技术来源和错误线索计算网页相关度。
def _web_result_score(query: str, result: dict[str, object]) -> float:
    query_tokens = _query_tokens(query)
    haystack = " ".join(str(result.get(key) or "") for key in ("title", "url", "snippet")).lower()
    if not query_tokens:
        return 0.0
    overlap = len([token for token in query_tokens if token in haystack])
    overlap_score = overlap / max(1, len(query_tokens))
    source_boost = 0.18 if result.get("source") in {"github", "stackoverflow"} else 0.05
    issue_boost = 0.08 if any(marker in haystack for marker in ("issue", "error", "exception", "bug", "fix")) else 0.0
    return round(min(1.0, overlap_score * 0.78 + source_boost + issue_boost), 4)


# 提取中英文查询词，供网页结果的关键词相关度计算使用。
def _query_tokens(text: str) -> set[str]:
    return {token.lower() for token in re.findall(r"[A-Za-z0-9_/\-.]+|[\u4e00-\u9fff]{2,}", text) if len(token) > 1}


# 校验检索参数并查询本地代码片段索引。
def _search_code(payload: dict[str, object]) -> dict[str, object]:
    query = _required_string(payload, "query")
    top_k = _bounded_int(payload, "top_k", default=5, minimum=1, maximum=20)
    hits = search_code(query, top_k=top_k)
    return {
        "status": "success",
        "summary": f"Matched {len(hits)} code snippets.",
        "hit_count": len(hits),
        "hits": hits,
    }


# 校验检索参数并查询本地文档索引。
def _knowledge_search(payload: dict[str, object]) -> dict[str, object]:
    query = _required_string(payload, "query")
    top_k = _bounded_int(payload, "top_k", default=5, minimum=1, maximum=20)
    hits = search_docs(query, top_k=top_k)
    return {
        "status": "success",
        "summary": f"Matched {len(hits)} knowledge documents.",
        "hit_count": len(hits),
        "hits": hits,
    }


# 在本地规范与文档范围内检索编码约定。
def _coding_standard_search(payload: dict[str, object]) -> dict[str, object]:
    query = _required_string(payload, "query")
    top_k = _bounded_int(payload, "top_k", default=5, minimum=1, maximum=20)
    hits = retrieve_local_context_for_scopes(query, ["standards", "docs"], top_k=top_k)
    return {
        "status": "success",
        "summary": f"Matched {len(hits)} coding-standard entries.",
        "hit_count": len(hits),
        "hits": hits,
    }


# 校验参数后调用 API 参考查询，转换为统一运行结果。
def _api_doc_search(payload: dict[str, object]) -> dict[str, object]:
    query = _required_string(payload, "query")
    top_k = _bounded_int(payload, "top_k", default=5, minimum=1, maximum=20)
    return runtime_result_to_dict(query_api_reference(query, top_k=top_k))


# 在本地表结构与文档范围内查找指定表的定义依据。
def _table_schema_search(payload: dict[str, object]) -> dict[str, object]:
    table = _required_string(payload, "table")
    hits = retrieve_local_context_for_scopes(table, ["schema", "docs"], top_k=5)
    return {
        "status": "success",
        "summary": f"Matched {len(hits)} schema references.",
        "table": table,
        "hit_count": len(hits),
        "hits": hits,
    }


# 按查询词检索函数、类和路由处理器的静态符号索引。
def _code_symbol_search(payload: dict[str, object]) -> dict[str, object]:
    query = _required_string(payload, "query")
    top_k = _bounded_int(payload, "top_k", default=10, minimum=1, maximum=50)
    symbols = search_symbols(query, top_k=top_k)
    return {
        "status": "success",
        "summary": f"Matched {len(symbols)} code symbols.",
        "symbols": symbols,
    }


# 限制种子和关联节点数量，返回局部源码调用图。
def _call_graph_query(payload: dict[str, object]) -> dict[str, object]:
    query = _required_string(payload, "query")
    top_k = _bounded_int(payload, "top_k", default=3, minimum=1, maximum=10)
    max_related = _bounded_int(payload, "max_related", default=8, minimum=1, maximum=50)
    graph = build_call_graph(query, top_k=top_k, max_related=max_related)
    return {
        "status": "success",
        "summary": f"Built call graph with {len(graph.get('nodes', []))} nodes.",
        "graph": graph,
    }


# 校验错误码后查询其运行时参考资料。
def _error_code_query(payload: dict[str, object]) -> dict[str, object]:
    return runtime_result_to_dict(query_error_code(_required_string(payload, "error_code")))


# 按可选追踪标识、关键词和接口路径查询有数量限制的日志。
def _log_query(payload: dict[str, object]) -> dict[str, object]:
    limit = _bounded_int(payload, "limit", default=20, minimum=1, maximum=50)
    return runtime_result_to_dict(
        query_logs(
            trace_id=_optional_string(payload, "trace_id"),
            keyword=_optional_string(payload, "keyword"),
            api_path=_optional_string(payload, "api_path"),
            limit=limit,
        )
    )


# 按关键词查找有限数量的历史工单样本。
def _ticket_query(payload: dict[str, object]) -> dict[str, object]:
    keyword = str(payload.get("keyword") or "")
    limit = _bounded_int(payload, "limit", default=5, minimum=1, maximum=20)
    return runtime_result_to_dict(query_tickets(keyword, limit=limit))


# 先执行只读策略校验，再要求人工确认，最后调用受控 SQL 执行器。
def _readonly_sql_query(payload: dict[str, object]) -> dict[str, object]:
    sql = _required_string(payload, "sql")
    max_rows = _bounded_int(payload, "max_rows", default=100, minimum=1, maximum=500)
    # 只读校验通过和人工确认是两个独立条件，均满足后才进入真实查询执行。
    validation = validate_readonly_sql(sql, max_rows)
    validation_payload = sql_validation_to_dict(validation)
    if not validation.allowed:
        return {
            "status": "blocked",
            "summary": "SQL did not pass readonly validation.",
            "data": {"validation": validation_payload, "columns": [], "rows": [], "row_count": 0},
        }
    if not bool(payload.get("human_confirmed")):
        return {
            "status": "requires_human_confirm",
            "summary": "readonly SQL execution requires human_confirmed=true.",
            "data": {"validation": validation_payload, "columns": [], "rows": [], "row_count": 0},
        }
    return runtime_result_to_dict(execute_readonly_sql(sql, max_rows=max_rows))


# 在支持的仓库文本中搜索匹配行，并限制扫描量和结果数量。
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


# 校验仓库内路径及行号区间，返回有行数上限的源码片段。
def _view_source_code(payload: dict[str, object]) -> dict[str, object]:
    file_path = _resolve_workspace_path(_required_string(payload, "file_path"))
    if not file_path.exists() or not file_path.is_file():
        raise FileNotFoundError(f"file_path does not exist: {_relative_path(file_path)}")
    line_start = _positive_int({"line_start": 1, **payload}, "line_start")
    line_end = _positive_int({"line_end": line_start + MAX_VIEW_LINES - 1, **payload}, "line_end")
    if "expected_content_sha256" in payload:
        raise ValueError("Hash-checked continuation requires a bound repository.")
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


# 查询运行日志并按服务名筛选，返回受数量限制的最近记录。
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


# 尝试编译查询正则，语法无效时退回字面量匹配。
def _compile_pattern(pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(pattern), re.IGNORECASE)


# 枚举支持的仓库文本文件，排除缓存、依赖和构建目录。
def _iter_text_files() -> Iterator[Path]:
    # Check application source before large report and evaluation archives.
    for directory, subdirs, names in REPO_ROOT.walk():
        subdirs[:] = sorted(
            (name for name in subdirs if name not in SKIP_DIRS),
            key=lambda name: (name != "app", name == "reports", name),
        )
        for name in sorted(names):
            path = directory / name
            if path.suffix.lower() in TEXT_EXTENSIONS and path.is_file() and not path.is_symlink():
                yield path


# 规范化相对或绝对路径，并验证最终路径仍位于仓库根目录内。
def _resolve_workspace_path(file_path: str) -> Path:
    candidate = Path(file_path)
    resolved = candidate.resolve() if candidate.is_absolute() else (REPO_ROOT / candidate).resolve()
    try:
        relative = resolved.relative_to(REPO_ROOT)
    except ValueError as exc:
        raise ValueError("file_path must stay inside repository workspace") from exc
    if any(part.casefold() == ".codeagent-attachments" for part in relative.parts):
        raise ValueError("Attachment storage is outside the source lookup scope")
    return resolved


# 优先生成仓库相对路径，仓库外路径保留其 POSIX 表示。
def _relative_path(file_path: Path) -> str:
    try:
        return file_path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return file_path.as_posix()


# 读取必填文本参数，拒绝缺失、非字符串和全空白内容。
def _required_string(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} is required")
    return value


# 读取正整数参数，拒绝布尔值、无效格式和非正数。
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


# 对可选正整数应用默认值，并限制在允许区间内。
def _bounded_int(payload: dict[str, object], key: str, *, default: int, minimum: int, maximum: int) -> int:
    if key not in payload or payload.get(key) is None:
        return default
    return max(minimum, min(_positive_int(payload, key), maximum))


# 读取可选参数并去除首尾空白，空文本转换为空值。
def _optional_string(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# 读取列表参数，转换并过滤为空的字符串项。
def _string_list(payload: dict[str, object], key: str) -> list[str]:
    value = payload.get(key)
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


_TOOL_HANDLERS: dict[str, Callable[[dict[str, object]], dict[str, object]]] = {
    # 只有 MCP server 可以访问这些本地实现；工作流侧必须通过 codeagent_mcp_client 调用。
    "search_code": _search_code,
    "api_doc_search": _api_doc_search,
    "code_symbol_search": _code_symbol_search,
    "call_graph_query": _call_graph_query,
    "knowledge_search": _knowledge_search,
    "table_schema_search": _table_schema_search,
    "coding_standard_search": _coding_standard_search,
    "error_code_query": _error_code_query,
    "log_query": _log_query,
    "readonly_sql_query": _readonly_sql_query,
    "ticket_query": _ticket_query,
    "search_knowledge_base": _search_knowledge_base,
    "deepresearch_retrieval": _deepresearch_retrieval,
    "web_search_engine": _web_search_engine,
    "grep_search_pattern": _grep_search_pattern,
    "view_source_code": _view_source_code,
    "fetch_latest_logs": _fetch_latest_logs,
}
