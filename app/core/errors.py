from __future__ import annotations

import logging
import uuid
from enum import StrEnum
from typing import Any, Mapping, Sequence

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import log_exception
from app.core.observability import get_trace_id


logger = logging.getLogger(__name__)


class ErrorCode(StrEnum):
    VALIDATION_ERROR = "VALIDATION_ERROR"
    AUTH_INVALID_CREDENTIALS = "AUTH_INVALID_CREDENTIALS"
    AUTH_UNAUTHORIZED = "AUTH_UNAUTHORIZED"
    AUTH_FORBIDDEN = "AUTH_FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    TASK_STATE_CONFLICT = "TASK_STATE_CONFLICT"
    POLICY_UNAVAILABLE = "POLICY_UNAVAILABLE"
    DEPENDENCY_UNAVAILABLE = "DEPENDENCY_UNAVAILABLE"
    RATE_LIMITED = "RATE_LIMITED"
    HTTP_ERROR = "HTTP_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    ATTACHMENT_NOT_FOUND = "attachment_not_found"
    ATTACHMENT_EXPIRED = "attachment_expired"
    ATTACHMENT_TOO_LARGE = "attachment_too_large"
    ATTACHMENT_CAPACITY = "attachment_capacity_exceeded"
    ATTACHMENT_MODEL_CHANGED = "attachment_model_config_changed"
    UNSUPPORTED_FILE_TYPE = "unsupported_file_type"


class ApiError(HTTPException):
    """带稳定分类的 HTTP 错误，其消息可以安全返回给接口调用方。"""

    # 保存公开错误码、可安全返回的消息以及可选详情和响应头。
    def __init__(
        self,
        status_code: int,
        code: ErrorCode | str,
        message: str,
        details: Sequence[Mapping[str, Any]] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=message, headers=dict(headers or {}))
        self.code = ErrorCode(code) if not isinstance(code, ErrorCode) else code
        self.message = message
        self.details = [dict(item) for item in details] if details else None


# 优先读取请求绑定的追踪编号，缺失时回退到当前上下文。
def _request_trace_id(request: Request) -> str:
    return (
        getattr(request.state, "trace_id", None)
        or get_trace_id()
        or request.headers.get("X-Trace-ID")
        or str(uuid.uuid4())
    )


# 使用统一错误信封生成 JSON 响应，并附带追踪编号。
def error_response(error: ApiError, request: Request) -> JSONResponse:
    trace_id = _request_trace_id(request)
    error_payload: dict[str, Any] = {
        "code": error.code.value,
        "message": error.message,
        "trace_id": trace_id,
    }
    if error.details:
        error_payload["details"] = error.details
    return JSONResponse(
        {"error": error_payload},
        status_code=error.status_code,
        headers={**dict(error.headers or {}), "X-Trace-ID": trace_id},
    )


# 将旧式 HTTP 异常转换为统一错误模型，兼容现有接口。
def _legacy_error(exc: StarletteHTTPException) -> ApiError:
    status_code = int(exc.status_code)
    code_and_message = {
        401: (ErrorCode.AUTH_UNAUTHORIZED, "Authentication required."),
        403: (ErrorCode.AUTH_FORBIDDEN, "Access denied."),
        404: (ErrorCode.NOT_FOUND, "Resource not found."),
        409: (ErrorCode.TASK_STATE_CONFLICT, "The requested state conflicts with current state."),
        429: (ErrorCode.RATE_LIMITED, "Too many requests."),
    }.get(status_code, (ErrorCode.HTTP_ERROR, "Request failed."))
    return ApiError(
        status_code,
        code_and_message[0],
        code_and_message[1],
        headers=exc.headers,
    )


# 提取参数校验错误的公开字段，避免将原始敏感输入带入响应。
def _validation_details(exc: RequestValidationError) -> list[dict[str, str]]:
    details: list[dict[str, str]] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ()))
        details.append(
            {
                "field": location,
                "code": str(error.get("type") or "invalid"),
                "message": (
                    "Field is required."
                    if error.get("type") == "missing"
                    else "Invalid value."
                ),
            }
        )
    return details


# 注册应用、参数校验、依赖与未知异常的统一处理器。
def register_exception_handlers(app: FastAPI) -> None:
    # 将应用明确声明的业务错误转换为标准响应。
    async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc, request)

    # 兼容旧 HTTP 异常并返回统一错误结构。
    async def handle_legacy_http_error(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        return error_response(_legacy_error(exc), request)

    # 将请求参数校验失败转换为附带安全详情的响应。
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return error_response(
            ApiError(
                422,
                ErrorCode.VALIDATION_ERROR,
                "Request validation failed.",
                details=_validation_details(exc),
            ),
            request,
        )

    # 记录数据库或队列依赖故障，并返回统一的依赖不可用错误。
    async def handle_dependency_error(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        trace_id = _request_trace_id(request)
        log_exception(
            logger,
            event="api_dependency_error",
            component="api",
            error_code=ErrorCode.DEPENDENCY_UNAVAILABLE.value,
            exception=exc,
            safe_fields={"trace_id": trace_id, "operation": "request"},
        )
        return error_response(
            ApiError(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "A required dependency is unavailable.",
            ),
            request,
        )

    # 记录未预期异常，对外返回不泄露内部细节的服务器错误。
    async def handle_unhandled_error(request: Request, exc: Exception) -> JSONResponse:
        trace_id = _request_trace_id(request)
        log_exception(
            logger,
            event="api_unhandled_error",
            component="api",
            error_code=ErrorCode.INTERNAL_ERROR.value,
            exception=exc,
            safe_fields={"trace_id": trace_id, "operation": "request"},
        )
        return error_response(
            ApiError(500, ErrorCode.INTERNAL_ERROR, "An internal error occurred."),
            request,
        )

    app.add_exception_handler(ApiError, handle_api_error)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, handle_validation_error)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, handle_legacy_http_error)  # type: ignore[arg-type]
    app.add_exception_handler(SQLAlchemyError, handle_dependency_error)  # type: ignore[arg-type]
    app.add_exception_handler(RedisError, handle_dependency_error)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, handle_unhandled_error)
