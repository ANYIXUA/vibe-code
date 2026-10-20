from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import sqlparse

from app.core.runtime import get_runtime
from app.services.policy_availability import (
    clear_policy_availability_state,
    load_policy_file,
)


FORBIDDEN_SQL_PATTERNS = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|create|grant|revoke|merge|call|execute|copy|vacuum)\b",
    re.IGNORECASE,
)
SQL_COMMENT_PATTERNS = re.compile(r"(--|/\*|\*/|#)")
SENSITIVE_FIELD_PATTERNS = re.compile(
    r"(password|passwd|secret|token|access_key|private_key|id_card|phone|mobile|email)",
    re.IGNORECASE,
)
LIMIT_PATTERN = re.compile(r"\blimit\s+(\d+)\b", re.IGNORECASE)
TABLE_PATTERN = re.compile(r"\b(?:from|join)\s+([`\"A-Za-z_][`\"A-Za-z0-9_.]*)", re.IGNORECASE)
SELECT_FIELDS_PATTERN = re.compile(r"^\s*select\s+(.*?)\s+from\s+", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True)
class ToolSpec:
    # 工具注册表是 Agent 可见工具白名单，权限决策仍由 Agent Profile 决定。
    name: str
    description: str
    risk_level: str
    auto_execute: bool
    requires_human_confirm: bool
    safety_controls: list[str]
    input_schema: dict[str, object]
    output_schema: dict[str, object]


@dataclass(frozen=True)
class SqlToolPolicy:
    # SQL policy 控制可查表/字段、禁止字段和需要脱敏的字段。
    allowed_tables: list[str]
    blocked_tables: list[str]
    allowed_fields: dict[str, list[str]]
    blocked_fields: dict[str, list[str]]
    masked_fields: dict[str, list[str]]
    allow_select_star_tables: list[str]


@dataclass(frozen=True)
class SqlValidationResult:
    allowed: bool
    normalized_sql: str
    risk_level: str
    reasons: list[str]
    enforced_controls: list[str]
    tables: list[str]
    selected_fields: list[str]
    effective_max_rows: int
    policy_violations: list[str]


RUNTIME_OUTPUT_SCHEMA = {"status": "string", "summary": "string", "data": "object"}
RETRIEVAL_OUTPUT_SCHEMA = {"hits": "list[retrieval_hit]", "status": "string"}


TOOL_REGISTRY = [
    ToolSpec(
        "search_code",
        "Search repository files and code snippets.",
        "low",
        True,
        False,
        ["read-only", "citations"],
        {"query": "string", "top_k": "int"},
        RETRIEVAL_OUTPUT_SCHEMA,
    ),
    ToolSpec(
        "api_doc_search",
        "Search local-only API documentation and route metadata; never calls external RAG.",
        "low",
        True,
        False,
        ["citations"],
        {"query": "string", "top_k": "int"},
        RETRIEVAL_OUTPUT_SCHEMA,
    ),
    ToolSpec(
        "code_symbol_search",
        "Search symbols, API handlers and line references.",
        "low",
        True,
        False,
        ["read-only"],
        {"query": "string", "top_k": "int"},
        {"symbols": "list[code_symbol]", "status": "string"},
    ),
    ToolSpec(
        "call_graph_query",
        "Query local call graph around matched symbols.",
        "low",
        True,
        False,
        ["read-only"],
        {"query": "string", "top_k": "int", "max_related": "int"},
        {"graph": "call_graph", "status": "string"},
    ),
    ToolSpec(
        "knowledge_search",
        "Search local-only README and docs knowledge; never calls external RAG.",
        "low",
        True,
        False,
        ["citations"],
        {"query": "string", "top_k": "int"},
        RETRIEVAL_OUTPUT_SCHEMA,
    ),
    ToolSpec(
        "table_schema_search",
        "Search local-only database schema metadata; never calls external RAG.",
        "medium",
        True,
        False,
        ["metadata-only"],
        {"table": "string"},
        {"columns": "list[column]", "status": "string"},
    ),
    ToolSpec(
        "coding_standard_search",
        "Search local-only coding standards; never calls external RAG.",
        "low",
        True,
        False,
        ["fixed sources"],
        {"query": "string", "top_k": "int"},
        RETRIEVAL_OUTPUT_SCHEMA,
    ),
    ToolSpec(
        "error_code_query",
        "Query local-only error code knowledge; never calls external RAG.",
        "low",
        True,
        False,
        ["fixed sources"],
        {"error_code": "string"},
        RUNTIME_OUTPUT_SCHEMA,
    ),
    ToolSpec(
        "log_query",
        "Query log snippets by trace id or keyword.",
        "medium",
        False,
        True,
        ["audit", "masking"],
        {"trace_id": "string|null", "keyword": "string|null", "api_path": "string|null", "limit": "int"},
        RUNTIME_OUTPUT_SCHEMA,
    ),
    ToolSpec(
        "readonly_sql_query",
        "Execute controlled readonly SQL.",
        "medium",
        False,
        True,
        ["SELECT only", "readonly account", "timeout", "limit", "masking", "audit", "table/field policy"],
        {"sql": "string", "max_rows": "int", "human_confirmed": "bool"},
        RUNTIME_OUTPUT_SCHEMA,
    ),
    ToolSpec(
        "ticket_query",
        "Query historical ticket samples.",
        "medium",
        False,
        True,
        ["audit", "masking"],
        {"keyword": "string", "limit": "int"},
        RUNTIME_OUTPUT_SCHEMA,
    ),
]


# 将受治理工具注册表转换为可序列化的规格列表。
def list_tool_specs() -> list[dict[str, object]]:
    return [asdict(tool) for tool in TOOL_REGISTRY]


# 按工具名称查找规格，未知名称返回空值。
def get_tool_spec(tool_name: str) -> ToolSpec | None:
    return next((tool for tool in TOOL_REGISTRY if tool.name == tool_name), None)


# 去除标识符两端的引用符和空白，并统一为小写。
def _normalize_identifier(identifier: str) -> str:
    return identifier.strip().strip("`\"[]").lower()


# 将集合或单个字符串统一为列表，不支持的类型返回空列表。
def _as_list(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple, set)):
        return list(value)
    if isinstance(value, str):
        return [value]
    return []


# 规范化策略标识符列表，去重并排序以稳定比较结果。
def _normalize_policy_values(values: Any) -> list[str]:
    return sorted({_normalize_identifier(str(value)) for value in _as_list(values) if str(value).strip()})


# 将按表配置的字段策略转换为规范化字典。
def _normalize_policy_mapping(value: Any) -> dict[str, list[str]]:
    if not isinstance(value, dict):
        return {}
    return {_normalize_identifier(str(key)): _normalize_policy_values(raw_values) for key, raw_values in value.items()}


# 将配置映射装配为表、字段、脱敏和星号查询控制策略。
def _policy_from_mapping(mapping: dict[str, Any]) -> SqlToolPolicy:
    return SqlToolPolicy(
        allowed_tables=_normalize_policy_values(mapping.get("allowed_tables", [])),
        blocked_tables=_normalize_policy_values(mapping.get("blocked_tables", [])),
        allowed_fields=_normalize_policy_mapping(mapping.get("allowed_fields", {})),
        blocked_fields=_normalize_policy_mapping(mapping.get("blocked_fields", {})),
        masked_fields=_normalize_policy_mapping(mapping.get("masked_fields", {})),
        allow_select_star_tables=_normalize_policy_values(mapping.get("allow_select_star_tables", [])),
    )


# 校验 SQL 策略的表名单和字段映射结构，再转换为策略对象。
def _parse_sql_tool_policy(text: str) -> SqlToolPolicy:
    mapping = json.loads(text)
    if not isinstance(mapping, dict):
        raise ValueError("SQL tool policy root must be an object")
    list_fields = ("allowed_tables", "blocked_tables", "allow_select_star_tables")
    mapping_fields = ("allowed_fields", "blocked_fields", "masked_fields")
    if not isinstance(mapping.get("allowed_tables"), list) or not mapping["allowed_tables"]:
        raise ValueError("SQL tool policy must define allowed_tables")
    if any(not isinstance(mapping.get(field), list) for field in list_fields):
        raise ValueError("SQL tool policy table fields must be arrays")
    if any(
        not isinstance(item, str) or not item.strip()
        for field in list_fields
        for item in mapping[field]
    ):
        raise ValueError("SQL tool policy table identifiers must be strings")
    for field in mapping_fields:
        value = mapping.get(field)
        if not isinstance(value, dict) or any(
            not isinstance(items, list) for items in value.values()
        ):
            raise ValueError("SQL tool policy field controls must be objects of arrays")
        if any(
            not isinstance(table, str)
            or not table.strip()
            or any(not isinstance(item, str) or not item.strip() for item in items)
            for table, items in value.items()
        ):
            raise ValueError("SQL tool policy field identifiers must be strings")
    return _policy_from_mapping(mapping)


# 解析策略文件位置，通过统一可用性管理器加载并验证策略。
def load_sql_tool_policy(path: str | Path | None = None) -> SqlToolPolicy:
    active_path = Path(path or get_runtime().settings.sql_tool_policy_path)
    if not active_path.is_absolute():
        active_path = Path(__file__).resolve().parents[2] / active_path
    return load_policy_file("sql_tool", active_path, _parse_sql_tool_policy)


# 清除 SQL 策略可用性状态，促使后续调用重新检查配置。
def clear_sql_tool_policy_cache() -> None:
    clear_policy_availability_state("sql_tool")


# 将请求行数限制在一至五百行之间，空值采用默认数量。
def _effective_max_rows(max_rows: int) -> int:
    return max(1, min(int(max_rows or 100), 500))


# 使用解析器要求输入只包含一条非空 SQL 语句。
def _single_statement(sql: str) -> tuple[object | None, list[str]]:
    statements = [statement for statement in sqlparse.parse(sql) if str(statement).strip().strip(";")]
    if len(statements) != 1:
        return None, ["Only one SQL statement is allowed."]
    return statements[0], []


# 移除语句末尾的一个分号，供后续多语句与 LIMIT 检查使用。
def _strip_one_trailing_semicolon(statement: str) -> str:
    stripped = statement.strip()
    if stripped.endswith(";"):
        return stripped[:-1].strip()
    return stripped


# 从查询中的表引用提取末级表名，规范化后按顺序去重。
def _extract_tables(statement: str) -> list[str]:
    tables = []
    for match in TABLE_PATTERN.finditer(statement):
        tables.append(_normalize_identifier(match.group(1).split(".")[-1]))
    return list(dict.fromkeys(tables))


# 拆分查询字段并去掉别名和引用符，保留星号字段标记。
def _split_selected_fields(raw_fields: str) -> list[str]:
    fields: list[str] = []
    for item in raw_fields.split(","):
        token = item.strip()
        if not token:
            continue
        token = re.split(r"\s+as\s+|\s+", token, maxsplit=1, flags=re.I)[0]
        if token == "*" or token.endswith(".*"):
            fields.append("*")
            continue
        fields.append(_normalize_identifier(token.split(".")[-1]))
    return list(dict.fromkeys(fields))


# 提取 SELECT 字段区间，转换为字段策略校验使用的列表。
def _extract_selected_fields(statement: str) -> list[str]:
    match = SELECT_FIELDS_PATTERN.search(statement)
    if not match:
        return []
    return _split_selected_fields(match.group(1))


# 按系统最大行数追加或下调 LIMIT，同时记录执行限制原因。
def _replace_or_append_limit(statement: str, effective_max_rows: int, reasons: list[str]) -> str:
    limit_match = LIMIT_PATTERN.search(statement)
    if not limit_match:
        reasons.append("LIMIT was appended by system policy.")
        return f"{statement} LIMIT {effective_max_rows}"
    current_limit = int(limit_match.group(1))
    if current_limit <= effective_max_rows:
        return statement
    reasons.append("LIMIT was reduced by system policy.")
    return LIMIT_PATTERN.sub(f"LIMIT {effective_max_rows}", statement, count=1)


# 合并全局星号配置与指定表的字段控制名单。
def _policy_values(mapping: dict[str, list[str]], table: str) -> set[str]:
    return set(mapping.get("*", [])) | set(mapping.get(table, []))


# 根据单表上下文或字段限定符确定字段归属，无法判断时返回空值。
def _table_for_field(tables: list[str], field: str) -> str | None:
    if len(tables) == 1:
        return tables[0]
    if "." in field:
        return field.rsplit(".", 1)[0]
    return None


# 检查表、字段及星号查询权限，汇总违规项并记录需要脱敏的字段。
def _apply_policy(
    tables: list[str],
    selected_fields: list[str],
    policy: SqlToolPolicy,
    reasons: list[str],
) -> list[str]:
    violations: list[str] = []
    allowed_tables = set(policy.allowed_tables)
    blocked_tables = set(policy.blocked_tables)
    star_allowed_tables = set(policy.allow_select_star_tables)

    for table in tables:
        if table in blocked_tables:
            violations.append(f"Table {table} is blocked by SQL policy.")
        if allowed_tables and table not in allowed_tables:
            violations.append(f"Table {table} is not in allowed_tables policy.")

    for field in selected_fields:
        if field == "*":
            for table in tables:
                if table not in star_allowed_tables:
                    violations.append(f"SELECT * is not allowed for table {table}.")
            continue

        table = _table_for_field(tables, field)
        if table is None and len(tables) > 1:
            violations.append(f"Unqualified field {field} is not allowed in multi-table SQL.")
            continue

        fields_to_check = tables if table is None else [table]
        for active_table in fields_to_check:
            if field in _policy_values(policy.blocked_fields, active_table):
                violations.append(f"Field {active_table}.{field} is blocked by SQL policy.")
            allowed_fields = _policy_values(policy.allowed_fields, active_table)
            if allowed_fields and field not in allowed_fields:
                violations.append(f"Field {active_table}.{field} is not in allowed_fields policy.")
            if field in _policy_values(policy.masked_fields, active_table):
                reasons.append(f"Field {active_table}.{field} will be masked by SQL policy.")

    return violations


# 依次检查单条 SELECT、危险语法、行数和表字段权限，生成只读校验结果。
def validate_readonly_sql(
    sql: str,
    max_rows: int = 100,
    policy: SqlToolPolicy | None = None,
) -> SqlValidationResult:
    normalized = " ".join(sql.strip().split())
    effective_max_rows = _effective_max_rows(max_rows)
    controls = [
        "single SELECT statement only",
        "parser-confirmed SELECT",
        "forbid DML/DDL/high-risk keywords",
        "table and field policy",
        f"limit rows to {effective_max_rows}",
        "mask sensitive fields",
        "write audit log",
    ]
    reasons: list[str] = []
    if not normalized:
        return SqlValidationResult(False, normalized, "high", ["SQL cannot be empty."], controls, [], [], effective_max_rows, [])

    parsed_statement, parser_errors = _single_statement(normalized)
    hard_blocked = bool(parser_errors)
    reasons.extend(parser_errors)

    statement = _strip_one_trailing_semicolon(normalized)
    if ";" in statement:
        hard_blocked = True
        if "Only one SQL statement is allowed." not in reasons:
            reasons.append("Only one SQL statement is allowed.")
    if parsed_statement is not None and parsed_statement.get_type() != "SELECT":
        hard_blocked = True
        reasons.append("Only SELECT queries are allowed.")
    if SQL_COMMENT_PATTERNS.search(statement):
        hard_blocked = True
        reasons.append("SQL comments are not allowed.")
    if FORBIDDEN_SQL_PATTERNS.search(statement):
        hard_blocked = True
        reasons.append("SQL contains forbidden write or admin keyword.")

    is_select = parsed_statement is not None and parsed_statement.get_type() == "SELECT"
    tables = _extract_tables(statement) if is_select else []
    selected_fields = _extract_selected_fields(statement) if is_select else []
    if is_select:
        statement = _replace_or_append_limit(statement, effective_max_rows, reasons)

    selected_part = statement.lower().split(" from ", 1)[0] if is_select else ""
    if selected_part and SENSITIVE_FIELD_PATTERNS.search(selected_part):
        reasons.append("Selected fields may contain sensitive data and must be masked.")

    active_policy = policy or load_sql_tool_policy()
    policy_violations = _apply_policy(tables, selected_fields, active_policy, reasons) if is_select else []
    if policy_violations:
        hard_blocked = True
    if not reasons and not policy_violations:
        reasons.append("SQL passed readonly validation.")

    return SqlValidationResult(
        allowed=not hard_blocked,
        normalized_sql=statement,
        risk_level="medium" if not hard_blocked else "high",
        reasons=list(dict.fromkeys(reasons)),
        enforced_controls=controls,
        tables=tables,
        selected_fields=selected_fields,
        effective_max_rows=effective_max_rows,
        policy_violations=list(dict.fromkeys(policy_violations)),
    )


# 将只读 SQL 校验结果转换为可输出的字典。
def sql_validation_to_dict(result: SqlValidationResult) -> dict[str, object]:
    return asdict(result)
