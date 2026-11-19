from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlglot import Dialect, ErrorLevel, exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import Scope, traverse_scope

from app.core.runtime import RuntimeContextNotBound, get_runtime
from app.services.policy_availability import (
    clear_policy_availability_state,
    load_policy_file,
)


SENSITIVE_FIELD_PATTERNS = re.compile(
    r"(password|passwd|secret|token|access_key|private_key|id_card|phone|mobile|email)",
    re.IGNORECASE,
)
_DEFAULT_READONLY_SCHEMA = "public"
_READONLY_SQL_NODES = {
    exp.Select, exp.From, exp.Join, exp.Subquery, exp.With, exp.CTE,
    exp.Table, exp.TableAlias, exp.Column, exp.Identifier, exp.Alias, exp.Star,
    exp.Literal, exp.Null, exp.Boolean, exp.Paren, exp.Tuple,
    exp.Where, exp.Group, exp.Having, exp.Order, exp.Ordered, exp.Limit, exp.Offset, exp.Distinct,
    exp.And, exp.Or, exp.Not, exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE,
    exp.Is, exp.In, exp.Between, exp.Like, exp.ILike, exp.Escape,
    exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.Neg,
    exp.Case, exp.If, exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max,
    exp.Lower, exp.Upper, exp.Coalesce, exp.Abs, exp.Round, exp.Length,
}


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
    masked_projection_indexes: list[int] = field(default_factory=list)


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


def _readonly_database_url_is_supported() -> bool:
    try:
        url = get_runtime().settings.readonly_database_url.strip()
    except RuntimeContextNotBound:
        return True
    try:
        return not url or make_url(url).get_backend_name() == "postgresql"
    except (ArgumentError, ValueError):
        return False


def _parse_readonly_select(sql: str, dialect: Dialect, reasons: list[str]) -> exp.Select | None:
    tokens = dialect.tokenize(sql)
    if any(token.comments for token in tokens):
        reasons.append("SQL comments are not allowed.")
        return None

    statements = dialect.parser(error_level=ErrorLevel.RAISE).parse(tokens, sql)
    if len(statements) != 1:
        reasons.append("Only one SQL statement is allowed.")
        return None
    statement = statements[0]
    if not isinstance(statement, exp.Select):
        reasons.append("Only SELECT queries are allowed.")
        if isinstance(statement, (exp.DDL, exp.DML, exp.Command)):
            reasons.append("SQL contains forbidden write or admin keyword.")
        return None

    for node in statement.walk():
        if (
            type(node) not in _READONLY_SQL_NODES
            or (isinstance(node, exp.Join) and (node.args.get("using") or node.method))
            or (isinstance(node, exp.With) and node.recursive)
            or (isinstance(node, exp.TableAlias) and node.columns)
            or (isinstance(node, exp.Star) and any(node.args.values()))
        ):
            reasons.append("SQL contains a construct outside the supported read-only SELECT syntax.")
            return None
    return normalize_identifiers(statement, dialect=dialect)


def _policy_values(mapping: dict[str, list[str]], table: str) -> set[str]:
    return set(mapping.get("*", [])) | set(mapping.get(table, []))


def _table_policy_key(table: exp.Table) -> str:
    # 用显式 schema 固定物理表，避免数据库 search_path 选择同名表。
    if not table.db:
        table.set("db", exp.to_identifier(_DEFAULT_READONLY_SCHEMA))
    return table.name if table.db == _DEFAULT_READONLY_SCHEMA else f"{table.db}.{table.name}"


def _check_sql_scopes(
    query: exp.Select,
    policy: SqlToolPolicy,
    reasons: list[str],
    violations: list[str],
) -> tuple[list[str], list[int]]:
    tables: dict[str, None] = {}
    table_references: set[int] = set()
    outputs: dict[Scope, dict[str, bool | None]] = {}
    masked_columns: dict[int, bool] = {}
    masked_indexes: list[int] = []
    scopes = traverse_scope(query)
    if len(scopes) != sum(isinstance(node, exp.Select) for node in query.walk()):
        violations.append("SQL contains a SELECT whose scope cannot be resolved.")
        return [], []

    for scope in scopes:
        projections = scope.expression.selects
        sources = scope.selected_sources
        base_tables: dict[str, str] = {}
        for alias, (reference, source) in sources.items():
            if isinstance(reference, exp.Table):
                table_references.add(id(reference))
            if isinstance(source, Scope):
                continue
            if (
                not isinstance(source, exp.Table)
                or not isinstance(source.this, exp.Identifier)
                or source.catalog
                or not source.name
                or "." in source.name
                or "." in source.db
            ):
                violations.append("SQL contains an unsupported table reference.")
                continue
            table = _table_policy_key(source)
            base_tables[alias] = table
            tables[table] = None
            if source.name in policy.blocked_tables or f"{source.db}.{source.name}" in policy.blocked_tables:
                violations.append(f"Table {table} is blocked by SQL policy.")
            if table not in policy.allowed_tables:
                violations.append(f"Table {table} is not in allowed_tables policy.")

        for star in scope.find_all(exp.Star):
            if isinstance(star.parent, exp.Count):
                continue
            projection = star.parent if isinstance(star.parent, exp.Column) else star
            qualifier = projection.table if isinstance(projection, exp.Column) else ""
            star_sources = [qualifier] if qualifier else list(sources)
            if len(projections) != 1 or projection is not projections[0] or not star_sources:
                violations.append("Only a standalone SELECT * projection can be authorized.")
                continue
            for alias in star_sources:
                table = base_tables.get(alias)
                if table is None:
                    violations.append("Cannot resolve the source of SELECT *.")
                elif (
                    table not in policy.allow_select_star_tables
                    or _policy_values(policy.blocked_fields, table)
                    or _policy_values(policy.allowed_fields, table)
                ):
                    violations.append(f"SELECT * is not allowed for table {table}.")

        for column in scope.find_all(exp.Column):
            if column.is_star:
                # The wildcard's source is checked above. A schema qualifier must
                # still identify that same physical table.
                if column.catalog or (
                    column.db
                    and (
                        column.table not in base_tables
                        or sources[column.table][1].db != column.db
                    )
                ):
                    violations.append("Cannot resolve the source of SELECT *.")
                continue
            name = column.name
            if (
                not column.table
                and isinstance(column.parent, exp.Ordered)
                and column.parent.parent is scope.expression.args.get("order")
                and sum(
                    isinstance(projection, (exp.Alias, exp.Column)) and projection.output_name == name
                    for projection in projections
                ) == 1
            ):
                continue

            alias = column.table or (next(iter(sources)) if len(sources) == 1 else "")
            if alias not in sources:
                violations.append(f"Cannot resolve table for field {column.sql()}.")
                continue
            _, source = sources[alias]
            if column.catalog or (
                column.db and (alias not in base_tables or source.db != column.db)
            ):
                violations.append(f"Cannot resolve table for field {column.sql()}.")
                continue

            if alias in base_tables:
                table = base_tables[alias]
                field_name = name.lower()
                if field_name in _policy_values(policy.blocked_fields, table):
                    violations.append(f"Field {table}.{field_name} is blocked by SQL policy.")
                allowed = _policy_values(policy.allowed_fields, table)
                if allowed and name not in allowed:
                    violations.append(f"Field {table}.{field_name} is not in allowed_fields policy.")
                configured_mask = field_name in _policy_values(policy.masked_fields, table)
                masked = configured_mask or bool(SENSITIVE_FIELD_PATTERNS.search(field_name))
                if configured_mask:
                    reasons.append(f"Field {table}.{field_name} will be masked by SQL policy.")
            else:
                masked = outputs.get(source, {}).get(name) if isinstance(source, Scope) else None
                if masked is None:
                    violations.append(f"Cannot resolve source field {column.sql()}.")
                    continue
            masked_columns[id(column)] = masked
            if not column.table:
                # Force the chosen binding instead of falling back to a whole-row
                # or parent-scope reference.
                column.set("table", exp.to_identifier(alias, quoted=True))

        output: dict[str, bool | None] = {}
        projection_masks = []
        for index, projection in enumerate(projections):
            masked = any(masked_columns.get(id(column)) for column in projection.find_all(exp.Column))
            if masked:
                projection_masks.append(index)
            if isinstance(projection, (exp.Alias, exp.Column)) and not projection.is_star:
                name = projection.output_name
                output[name] = None if name in output else masked
        outputs[scope] = output
        if scope.is_root:
            masked_indexes = projection_masks

    if table_references != {id(table) for table in query.find_all(exp.Table)}:
        violations.append("SQL contains a table whose scope cannot be resolved.")
    return list(tables), masked_indexes


def _apply_top_level_limit(query: exp.Select, max_rows: int, reasons: list[str]) -> bool:
    limit = query.args.get("limit")
    if limit is None:
        query.limit(max_rows, copy=False)
        reasons.append("LIMIT was appended by system policy.")
        return True
    amount = limit.expression
    if not isinstance(amount, exp.Literal) or not amount.is_int:
        reasons.append("LIMIT must be a non-negative integer.")
        return False
    if int(amount.this) > max_rows:
        query.limit(max_rows, copy=False)
        reasons.append("LIMIT was reduced by system policy.")
    return True


def validate_readonly_sql(
    sql: str,
    max_rows: int = 100,
    policy: SqlToolPolicy | None = None,
) -> SqlValidationResult:
    normalized = sql.strip()
    effective_max_rows = _effective_max_rows(max_rows)
    controls = [
        "single SELECT statement only",
        "AST-validated read-only SELECT",
        "forbid DML/DDL/unsupported syntax",
        "table and field policy",
        f"limit rows to {effective_max_rows}",
        "mask sensitive fields",
        "write audit log",
    ]
    reasons: list[str] = []
    violations: list[str] = []
    tables: list[str] = []
    fields: list[str] = []
    masked_indexes: list[int] = []
    allowed = False
    if not normalized:
        reasons.append("SQL cannot be empty.")
    elif not _readonly_database_url_is_supported():
        reasons.append("READONLY_DATABASE_URL must be a PostgreSQL DSN.")
    else:
        dialect = Dialect.get_or_raise("postgres")
        try:
            query = _parse_readonly_select(normalized, dialect, reasons)
            if query is not None:
                active_policy = policy or load_sql_tool_policy()
                tables, masked_indexes = _check_sql_scopes(query, active_policy, reasons, violations)
                fields = [
                    column.name
                    for projection in query.selects
                    for column in projection.find_all(exp.Column)
                ]
                if any(isinstance(projection, exp.Star) for projection in query.selects):
                    fields.append("*")
                if not violations and _apply_top_level_limit(query, effective_max_rows, reasons):
                    normalized = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
                    allowed = True
        except (SqlglotError, RecursionError, ValueError):
            reasons.append("SQL could not be parsed or represented as a supported read-only SELECT.")

    if allowed and not reasons:
        reasons.append("SQL passed readonly validation.")
    return SqlValidationResult(
        allowed=allowed,
        normalized_sql=normalized,
        risk_level="medium" if allowed else "high",
        reasons=list(dict.fromkeys(reasons)),
        enforced_controls=controls,
        tables=tables,
        selected_fields=list(dict.fromkeys(fields)),
        effective_max_rows=effective_max_rows,
        policy_violations=list(dict.fromkeys(violations)),
        masked_projection_indexes=masked_indexes,
    )


# 将只读 SQL 校验结果转换为可输出的字典。
def sql_validation_to_dict(result: SqlValidationResult) -> dict[str, object]:
    payload = asdict(result)
    payload.pop("masked_projection_indexes")
    return payload
