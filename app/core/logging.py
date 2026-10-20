import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any, Mapping


REDACTED = "[REDACTED]"
SENSITIVE_KEY_PARTS = (
    "api_key",
    "authorization",
    "cookie",
    "credential",
    "database_url",
    "password",
    "private_key",
    "secret",
    "token",
)
STRUCTURED_FIELD_ALLOWLIST = frozenset(
    {
        "attempt",
        "component",
        "duration_ms",
        "error_code",
        "event",
        "exception_type",
        "metadata",
        "method",
        "operation",
        "path",
        "retry_delay_ms",
        "status_code",
        "task_id",
        "trace_id",
        "user_id",
    }
)
_URL_CREDENTIALS = re.compile(
    r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<userinfo>[^/@\s]+)@",
    re.I,
)
_BEARER_VALUE = re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/=-]+")
_SENSITIVE_NAME_PATTERN = (
    r"access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|"
    r"database[_-]?url|private[_-]?key|authorization|credential|password|secret|cookie|token|dsn"
)
_SENSITIVE_KEY_PATTERN = (
    rf'(?:"(?:{_SENSITIVE_NAME_PATTERN})"|'
    rf"'(?:{_SENSITIVE_NAME_PATTERN})'|"
    rf"\b(?:{_SENSITIVE_NAME_PATTERN})\b)"
)
_DOUBLE_QUOTED_SECRET = re.compile(
    rf"(?i)(?P<prefix>{_SENSITIVE_KEY_PATTERN}\s*[:=]\s*)"
    r'"(?P<value>(?:\\.|[^"\\])*)"'
)
_SINGLE_QUOTED_SECRET = re.compile(
    rf"(?i)(?P<prefix>{_SENSITIVE_KEY_PATTERN}\s*[:=]\s*)"
    r"'(?P<value>(?:\\.|[^'\\])*)'"
)
_QUERY_SECRET = re.compile(
    rf"(?i)(?P<prefix>[?&](?:{_SENSITIVE_NAME_PATTERN})=)[^&#\s\"']+"
)
_NAMED_SECRET = re.compile(
    rf"(?i)(?P<prefix>{_SENSITIVE_KEY_PATTERN}\s*[:=]\s*)"
    r"(?![\"'])(?P<value>[^\s,;}]+)"
)
_COMPACT_JWT = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\."
    r"[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])"
)


# 识别密钥、令牌、密码等需要脱敏的字段名称。
def _is_sensitive_key(key: object) -> bool:
    normalized = str(key).strip().casefold().replace("-", "_")
    return any(part in normalized for part in SENSITIVE_KEY_PARTS)


# 对文本中的连接凭证、访问令牌等敏感片段进行替换。
def _redact_text(value: str) -> str:
    redacted = _DOUBLE_QUOTED_SECRET.sub(
        lambda match: f'{match.group("prefix")}"{REDACTED}"',
        value,
    )
    redacted = _SINGLE_QUOTED_SECRET.sub(
        lambda match: f"{match.group('prefix')}'{REDACTED}'",
        redacted,
    )
    redacted = _QUERY_SECRET.sub(
        lambda match: f"{match.group('prefix')}{REDACTED}",
        redacted,
    )
    redacted = _BEARER_VALUE.sub("Bearer [REDACTED]", redacted)
    redacted = _URL_CREDENTIALS.sub(
        lambda match: f"{match.group('scheme')}[REDACTED]@",
        redacted,
    )
    redacted = _NAMED_SECRET.sub(
        lambda match: f"{match.group('prefix')}{REDACTED}",
        redacted,
    )
    return _COMPACT_JWT.sub(REDACTED, redacted)


# 递归脱敏字典、序列和文本，供日志及公开摘要复用。
def redact_sensitive_data(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): REDACTED if _is_sensitive_key(key) else redact_sensitive_data(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_sensitive_data(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _redact_text(str(value))


class JsonFormatter(logging.Formatter):
    # 将日志记录编码为 JSON，并在输出前清理敏感内容。
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_sensitive_data(record.getMessage()),
        }
        for key in STRUCTURED_FIELD_ALLOWLIST:
            if hasattr(record, key):
                payload[key] = redact_sensitive_data(getattr(record, key))
        if record.exc_info:
            payload["exception_type"] = record.exc_info[0].__name__
        return json.dumps(payload, ensure_ascii=False)


# 记录分类异常及允许公开的关联字段，避免直接输出敏感异常内容。
def log_exception(
    target_logger: logging.Logger,
    *,
    event: str,
    component: str,
    error_code: str,
    exception: BaseException,
    safe_fields: Mapping[str, Any] | None = None,
    level: int = logging.ERROR,
) -> None:
    fields = {
        key: redact_sensitive_data(value)
        for key, value in dict(safe_fields or {}).items()
        if key in STRUCTURED_FIELD_ALLOWLIST
    }
    fields.update(
        {
            "event": event,
            "component": component,
            "error_code": error_code,
            "exception_type": type(exception).__name__,
        }
    )
    trace_suffix = f" trace_id={fields['trace_id']}" if fields.get("trace_id") else ""
    target_logger.log(level, f"{event}{trace_suffix}", extra=fields)


# 配置根日志等级及结构化输出处理器。
def setup_logging(level: str) -> None:
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(level.upper())
