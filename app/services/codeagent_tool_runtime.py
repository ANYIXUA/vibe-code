from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.core.config import Settings
from app.core.runtime import get_runtime
from app.services.codeagent_retrieval import search_api_docs
from app.services.codeagent_tools import (
    SENSITIVE_FIELD_PATTERNS,
    SqlToolPolicy,
    load_sql_tool_policy,
    sql_validation_to_dict,
    validate_readonly_sql,
)


@dataclass(frozen=True)
class RuntimeToolResult:
    # 所有运行时工具统一返回这三个字段，方便 API、审计和 writer 复用。
    status: str
    summary: str
    data: dict[str, object]


ERROR_CODE_KNOWLEDGE = {
    "400": {"meaning": "Bad request or invalid parameters.", "suggestions": ["Check request body and schema."]},
    "401": {"meaning": "Authentication failed.", "suggestions": ["Refresh token and verify JWT settings."]},
    "403": {"meaning": "Authenticated but forbidden.", "suggestions": ["Check role and ownership constraints."]},
    "404": {"meaning": "Route or resource not found.", "suggestions": ["Check URL prefix and resource id."]},
    "422": {"meaning": "FastAPI request validation failed.", "suggestions": ["Check Pydantic model and request body."]},
    "500": {"meaning": "Unhandled server error.", "suggestions": ["Use trace id to inspect API and Worker logs."]},
    "503": {"meaning": "Service temporarily unavailable.", "suggestions": ["Check dependencies and queue backlog."]},
}


# 获取带时区的 UTC 时间，供演示日志统一构造时间戳。
def _now() -> datetime:
    return datetime.now(timezone.utc)


# 构造本地演示日志样本，供查询工具展示过滤行为。
def _sample_logs() -> list[dict[str, object]]:
    # 当前是本地演示日志，真实内网可以替换成日志平台查询接口。
    now = _now()
    return [
        {
            "timestamp": (now - timedelta(minutes=3)).isoformat(),
            "trace_id": "demo-trace-422",
            "service": "api",
            "level": "warning",
            "api_path": "/api/v1/code-agent/tasks",
            "status_code": 422,
            "message": "Request validation failed: field 'query' is required.",
        },
        {
            "timestamp": (now - timedelta(minutes=12)).isoformat(),
            "trace_id": "demo-trace-worker",
            "service": "worker",
            "level": "info",
            "api_path": "codeagent_tasks_stream",
            "status_code": 200,
            "message": "CodeAgent workflow completed.",
        },
    ]


# 从内置错误码知识中返回含义与建议，无命中时列出已知编码。
def query_error_code(error_code: str) -> RuntimeToolResult:
    normalized = str(error_code).strip()
    item = ERROR_CODE_KNOWLEDGE.get(normalized)
    if not item:
        return RuntimeToolResult(
            "not_found",
            f"Error code {normalized} was not found.",
            {"known_codes": sorted(ERROR_CODE_KNOWLEDGE)},
        )
    return RuntimeToolResult("success", f"{normalized}: {item['meaning']}", {"error_code": normalized, **item})


# 按链路标识、接口路径和关键词过滤演示日志，并限制返回条数。
def query_logs(
    *,
    trace_id: str | None = None,
    keyword: str | None = None,
    api_path: str | None = None,
    limit: int = 20,
) -> RuntimeToolResult:
    normalized_keyword = (keyword or "").lower().strip()
    normalized_path = (api_path or "").lower().strip()
    normalized_trace_id = (trace_id or "").lower().strip()
    matched = []
    for item in _sample_logs():
        haystack = " ".join(str(value) for value in item.values()).lower()
        if normalized_trace_id and normalized_trace_id != str(item.get("trace_id", "")).lower():
            continue
        if normalized_path and normalized_path not in str(item.get("api_path", "")).lower():
            continue
        if normalized_keyword and normalized_keyword not in haystack:
            continue
        matched.append(item)
    matched = matched[: max(1, min(limit, 50))]
    return RuntimeToolResult("success", f"Matched {len(matched)} log entries.", {"logs": matched, "source": "local_demo_logs"})


# 在内置历史工单样本中匹配关键词并返回有界结果。
def query_tickets(keyword: str, limit: int = 5) -> RuntimeToolResult:
    tickets = [
        {
            "ticket_id": "TCK-1001",
            "title": "FastAPI 422 caused by missing request field",
            "root_cause": "Client payload missed required field.",
            "resolution": "Align request body with Pydantic schema.",
        },
        {
            "ticket_id": "TCK-1002",
            "title": "Readonly SQL validator blocked dangerous statement",
            "root_cause": "Write SQL attempted through Agent tool.",
            "resolution": "Use SELECT and route writes to manual change workflow.",
        },
    ]
    normalized = keyword.lower().strip()
    matched = [
        item
        for item in tickets
        if not normalized or normalized in " ".join(str(value) for value in item.values()).lower()
    ][: max(1, min(limit, 20))]
    return RuntimeToolResult("success", f"Matched {len(matched)} historical tickets.", {"tickets": matched})


# 通过 API 文档检索服务取得引用，再封装为统一运行时工具结果。
def query_api_reference(query: str, top_k: int = 5) -> RuntimeToolResult:
    hits = search_api_docs(query, top_k=top_k)
    return RuntimeToolResult("success", f"Matched {len(hits)} API references.", {"hits": hits})


# 按敏感字段规则或强制标记遮罩字段值，空值原样保留。
def _mask_value(field_name: str, value: Any, force: bool = False) -> Any:
    if value is None:
        return None
    if force or SENSITIVE_FIELD_PATTERNS.search(field_name):
        text_value = str(value)
        return "***" if len(text_value) <= 4 else f"{text_value[:2]}***{text_value[-2:]}"
    return value


# 合并全局通配规则与指定表规则，得到字段策略集合。
def _policy_values(mapping: dict[str, list[str]], table: str) -> set[str]:
    return set(mapping.get("*", [])) | set(mapping.get(table, []))


# 规范列名后综合敏感字段模式与表级策略判断是否脱敏。
def _should_mask_column(column_name: str, tables: list[str], policy: SqlToolPolicy) -> bool:
    normalized = column_name.strip().strip("`\"[]").split(".")[-1].lower()
    if SENSITIVE_FIELD_PATTERNS.search(normalized):
        return True
    return any(normalized in _policy_values(policy.masked_fields, table) for table in tables or ["*"])


# 在 PostgreSQL 当前事务设置语句超时，限制只读查询占用时间。
def _apply_statement_timeout(connection: Connection, settings: Settings) -> None:
    if connection.dialect.name != "postgresql":
        return
    timeout_ms = max(1, int(settings.readonly_sql_timeout_seconds or 5)) * 1000
    connection.exec_driver_sql(f"SET LOCAL statement_timeout = {timeout_ms}")


# 在 PostgreSQL 下设置只读事务和语句超时；其他数据库连接跳过此步骤。
def _apply_readonly_transaction(connection: Connection, settings: Settings) -> None:
    """执行 SQL 前建立 PostgreSQL 侧的只读事务边界；其他数据库直接返回。"""
    if connection.dialect.name != "postgresql":
        return
    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
    _apply_statement_timeout(connection, settings)


# 只使用已绑定的只读引擎，在策略校验和限行后执行查询并脱敏返回值。
def execute_readonly_sql(
    sql: str,
    max_rows: int = 100,
    *,
    settings: Settings | None = None,
    policy: SqlToolPolicy | None = None,
) -> RuntimeToolResult:
    # SQL 执行只能使用只读 DSN；主库 Session 不进入这个函数。
    runtime = get_runtime()
    if (
        settings is not None
        and settings.readonly_database_url.strip() != runtime.settings.readonly_database_url.strip()
    ):
        return RuntimeToolResult(
            "blocked",
            "Readonly SQL settings do not match the bound readonly database engine.",
            {"validation": None, "columns": [], "rows": [], "row_count": 0},
        )
    active_settings = runtime.settings
    readonly_database_url = active_settings.readonly_database_url.strip()
    if not readonly_database_url or runtime.readonly_engine is None:
        return RuntimeToolResult(
            "blocked",
            "READONLY_DATABASE_URL is not configured for readonly SQL execution.",
            {"validation": None, "columns": [], "rows": [], "row_count": 0},
        )

    active_policy = policy or load_sql_tool_policy(active_settings.sql_tool_policy_path)
    configured_max_rows = max(1, min(int(max_rows or 100), int(active_settings.readonly_sql_max_rows or 100), 500))
    validation = validate_readonly_sql(sql, configured_max_rows, policy=active_policy)
    validation_payload = sql_validation_to_dict(validation)
    if not validation.allowed:
        return RuntimeToolResult(
            "blocked",
            "SQL did not pass readonly validation.",
            {"validation": validation_payload, "columns": [], "rows": [], "row_count": 0},
        )

    try:
        with runtime.readonly_engine.begin() as connection:
            # PostgreSQL 下先启用只读事务，再执行规范化 SQL；其他数据库跳过事务设置。
            _apply_readonly_transaction(connection, active_settings)
            result = connection.execute(text(validation.normalized_sql))
            rows = result.fetchmany(validation.effective_max_rows)
            raw_rows = [dict(row._mapping) for row in rows]
    except Exception as exc:
        return RuntimeToolResult(
            "failed",
            f"SQL execution failed: {exc}",
            {"validation": validation_payload, "columns": [], "rows": [], "row_count": 0},
        )

    masked_rows = [
        {
            field: _mask_value(field, value, force=_should_mask_column(field, validation.tables, active_policy))
            for field, value in row.items()
        }
        for row in raw_rows
    ]
    columns = list(masked_rows[0].keys()) if masked_rows else []
    return RuntimeToolResult(
        "success",
        f"Readonly SQL returned {len(masked_rows)} rows.",
        {
            "validation": validation_payload,
            "columns": columns,
            "rows": masked_rows,
            "row_count": len(masked_rows),
            "sensitive_columns_masked": [
                column for column in columns if _should_mask_column(column, validation.tables, active_policy)
            ],
        },
    )


# 将统一运行时结果转换为普通字典，供 API 与上层工具复用。
def runtime_result_to_dict(result: RuntimeToolResult) -> dict[str, object]:
    return asdict(result)
