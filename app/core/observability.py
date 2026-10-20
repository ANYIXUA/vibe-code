from __future__ import annotations

import logging
import time
import uuid
from contextvars import ContextVar

from fastapi import Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from redis.exceptions import ResponseError
from sqlalchemy import func, select
from starlette.middleware.base import RequestResponseEndpoint

from app.core.logging import log_exception


trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)
logger = logging.getLogger(__name__)

HTTP_REQUESTS_TOTAL = Counter(
    "codeagent_http_requests_total",
    "Total HTTP requests processed by the API.",
    ["method", "path", "status_code"],
)
HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "codeagent_http_request_duration_seconds",
    "HTTP request latency in seconds.",
    ["method", "path"],
)
CODEAGENT_TASK_STATUS_GAUGE = Gauge(
    "codeagent_task_status_total",
    "CodeAgent task count grouped by status.",
    ["status"],
)
CODEAGENT_TASK_RETRY_WAITING_GAUGE = Gauge(
    "codeagent_task_retry_waiting_total",
    "Queued tasks waiting for retry dispatch.",
)
CODEAGENT_STREAM_LENGTH_GAUGE = Gauge(
    "codeagent_task_stream_length",
    "Redis Stream length for CodeAgent tasks.",
)
CODEAGENT_STREAM_PENDING_GAUGE = Gauge(
    "codeagent_task_stream_pending_total",
    "Pending entries in Redis Stream consumer group.",
)
CODEAGENT_RETRY_SCHEDULE_GAUGE = Gauge(
    "codeagent_task_retry_schedule_total",
    "Retry scheduler ZSET size.",
)
CODEAGENT_DLQ_LENGTH_GAUGE = Gauge(
    "codeagent_task_dlq_total",
    "Dead-letter queue stream length.",
)
CODEAGENT_TOOL_CALLS_TOTAL = Counter(
    "codeagent_tool_calls_total",
    "Total CodeAgent tool calls grouped by tool, status and risk level.",
    ["tool_name", "status", "risk_level"],
)
CODEAGENT_TOOL_CALL_DURATION_SECONDS = Histogram(
    "codeagent_tool_call_duration_seconds",
    "CodeAgent tool call latency in seconds.",
    ["tool_name"],
)
CODEAGENT_AGENT_NODE_DURATION_SECONDS = Histogram(
    "codeagent_agent_node_duration_seconds",
    "CodeAgent workflow node latency in seconds.",
    ["node_name", "status"],
)
CODEAGENT_RETRIEVAL_HITS_TOTAL = Counter(
    "codeagent_retrieval_hits_total",
    "Total CodeAgent retrieval hits grouped by source type.",
    ["source_type"],
)
CODEAGENT_ANSWER_CITATION_RATIO = Gauge(
    "codeagent_answer_citation_ratio",
    "Latest CodeAgent answer citation ratio.",
)
CODEAGENT_MCP_QUEUE_DEPTH = Gauge(
    "codeagent_mcp_queue_depth",
    "Current number of pending CodeAgent MCP calls.",
)
CODEAGENT_MCP_BACKPRESSURE_TOTAL = Counter(
    "codeagent_mcp_backpressure_total",
    "Total CodeAgent MCP calls rejected because the bounded queue was full.",
)
CODEAGENT_MCP_STARTUP_TIMEOUTS_TOTAL = Counter(
    "codeagent_mcp_startup_timeouts_total",
    "Total CodeAgent MCP session startup timeouts.",
)
CODEAGENT_MCP_CALL_TIMEOUTS_TOTAL = Counter(
    "codeagent_mcp_call_timeouts_total",
    "Total CodeAgent MCP call deadline expirations.",
    ["tool_name"],
)
CODEAGENT_MCP_SESSION_RESTARTS_TOTAL = Counter(
    "codeagent_mcp_session_restarts_total",
    "Total CodeAgent MCP session restarts after invalidation.",
)
CODEAGENT_MCP_STALE_RESULTS_TOTAL = Counter(
    "codeagent_mcp_stale_results_total",
    "Total late MCP results discarded from invalid session generations.",
)
CODEAGENT_MCP_RESULT_TRUNCATIONS_TOTAL = Counter(
    "codeagent_mcp_result_truncations_total",
    "Total CodeAgent MCP results truncated at the result boundary.",
    ["tool_name"],
)
CODEAGENT_MCP_CALL_DURATION_SECONDS = Histogram(
    "codeagent_mcp_call_duration_seconds",
    "CodeAgent MCP session call latency in seconds.",
    ["tool_name", "status"],
)


# 获取当前请求或执行上下文中的追踪编号。
def get_trace_id() -> str | None:
    return trace_id_var.get()


# 按工具、状态和风险级别累计调用次数及耗时指标。
def record_tool_call(tool_name: str, status: str, risk_level: str, duration_seconds: float) -> None:
    CODEAGENT_TOOL_CALLS_TOTAL.labels(
        tool_name=tool_name, status=status, risk_level=risk_level
    ).inc()
    CODEAGENT_TOOL_CALL_DURATION_SECONDS.labels(tool_name=tool_name).observe(
        max(0.0, duration_seconds)
    )


# 记录 Agent 阶段的执行耗时和状态。
def record_agent_node_duration(node_name: str, status: str, duration_seconds: float) -> None:
    CODEAGENT_AGENT_NODE_DURATION_SECONDS.labels(node_name=node_name, status=status).observe(
        max(0.0, duration_seconds)
    )


# 根据命中结果更新检索数量等指标。
def record_retrieval_results(hits: list[dict[str, object]]) -> None:
    for hit in hits:
        CODEAGENT_RETRIEVAL_HITS_TOTAL.labels(
            source_type=str(hit.get("source_type") or "unknown")
        ).inc()


# 记录最终答复中已引用证据的占比。
def record_answer_citation_ratio(cited_count: int, total_count: int) -> None:
    CODEAGENT_ANSWER_CITATION_RATIO.set(0 if total_count <= 0 else cited_count / total_count)


# 更新 MCP 调用请求队列的当前深度。
def record_mcp_queue_depth(depth: int) -> None:
    CODEAGENT_MCP_QUEUE_DEPTH.set(max(0, depth))


# 累计 MCP 队列触发背压拒绝的次数。
def record_mcp_backpressure() -> None:
    CODEAGENT_MCP_BACKPRESSURE_TOTAL.inc()


# 累计 MCP 子进程或会话启动超时的次数。
def record_mcp_startup_timeout() -> None:
    CODEAGENT_MCP_STARTUP_TIMEOUTS_TOTAL.inc()


# 按工具累计 MCP 调用超时次数。
def record_mcp_call_timeout(tool_name: str) -> None:
    CODEAGENT_MCP_CALL_TIMEOUTS_TOTAL.labels(tool_name=tool_name).inc()


# 累计 MCP 会话被重新建立的次数。
def record_mcp_session_restart() -> None:
    CODEAGENT_MCP_SESSION_RESTARTS_TOTAL.inc()


# 累计失效会话产生的迟到结果数量。
def record_mcp_stale_result() -> None:
    CODEAGENT_MCP_STALE_RESULTS_TOTAL.inc()


# 累计工具结果因大小限制而被截断的次数。
def record_mcp_result_truncation(tool_name: str) -> None:
    CODEAGENT_MCP_RESULT_TRUNCATIONS_TOTAL.labels(tool_name=tool_name).inc()


# 按工具和调用结果记录 MCP 执行耗时。
def record_mcp_call_duration(tool_name: str, status: str, duration_seconds: float) -> None:
    CODEAGENT_MCP_CALL_DURATION_SECONDS.labels(
        tool_name=tool_name,
        status=status,
    ).observe(max(0.0, duration_seconds))


# 优先使用路由模板作为指标标签，避免动态编号造成标签膨胀。
def _route_path(request: Request) -> str:
    route = request.scope.get("route")
    return getattr(route, "path", request.url.path)


# 从数据库与 Redis 刷新任务状态、待确认消息、重试和死信积压。
def refresh_operational_metrics() -> None:
    from app.core.runtime import get_runtime
    from app.db.models import CodeAgentTask

    runtime = get_runtime()
    settings = runtime.settings
    db = runtime.session_factory()
    try:
        status_rows = db.execute(
            select(CodeAgentTask.status, func.count(CodeAgentTask.id))
            .where(CodeAgentTask.is_deleted.is_(False))
            .group_by(CodeAgentTask.status)
        ).all()
        status_map = {str(status): int(count) for status, count in status_rows}
        for status in ("queued", "running", "completed", "failed"):
            CODEAGENT_TASK_STATUS_GAUGE.labels(status=status).set(status_map.get(status, 0))
        retry_waiting = int(
            db.scalar(
                select(func.count(CodeAgentTask.id)).where(
                    CodeAgentTask.status == "queued",
                    CodeAgentTask.is_deleted.is_(False),
                    CodeAgentTask.next_retry_at.is_not(None),
                )
            )
            or 0
        )
        CODEAGENT_TASK_RETRY_WAITING_GAUGE.set(retry_waiting)
    finally:
        db.close()

    redis_client = runtime.redis_client
    try:
        CODEAGENT_STREAM_LENGTH_GAUGE.set(redis_client.xlen(settings.redis_codeagent_stream))
    except ResponseError:
        CODEAGENT_STREAM_LENGTH_GAUGE.set(0)
    try:
        pending_info = redis_client.xpending(
            settings.redis_codeagent_stream, settings.redis_codeagent_group
        )
        CODEAGENT_STREAM_PENDING_GAUGE.set(int(pending_info.get("pending", 0)))
    except ResponseError:
        CODEAGENT_STREAM_PENDING_GAUGE.set(0)
    CODEAGENT_RETRY_SCHEDULE_GAUGE.set(redis_client.zcard(settings.redis_codeagent_retry_schedule))
    try:
        CODEAGENT_DLQ_LENGTH_GAUGE.set(redis_client.xlen(settings.redis_codeagent_dlq_stream))
    except ResponseError:
        CODEAGENT_DLQ_LENGTH_GAUGE.set(0)


# 绑定请求追踪上下文，并在请求结束时记录日志、耗时和状态指标。
async def observability_middleware(
    request: Request,
    call_next: RequestResponseEndpoint,
) -> Response:
    trace_id = request.headers.get("X-Trace-ID") or str(uuid.uuid4())
    request.state.trace_id = trace_id
    token = trace_id_var.set(trace_id)
    start = time.perf_counter()
    status_code = 500
    response: Response | None = None
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        duration_seconds = time.perf_counter() - start
        path = _route_path(request)
        HTTP_REQUESTS_TOTAL.labels(
            method=request.method, path=path, status_code=str(status_code)
        ).inc()
        HTTP_REQUEST_DURATION_SECONDS.labels(method=request.method, path=path).observe(
            duration_seconds
        )
        logger.info(
            "HTTP request completed",
            extra={
                "trace_id": trace_id,
                "method": request.method,
                "path": path,
                "status_code": status_code,
                "duration_ms": round(duration_seconds * 1000, 2),
            },
        )
        if response is not None:
            response.headers["X-Trace-ID"] = trace_id
        trace_id_var.reset(token)


# 尽力刷新运行指标，再返回 Prometheus 格式的采集结果。
def metrics_response() -> Response:
    try:
        refresh_operational_metrics()
    except Exception as exc:
        log_exception(
            logger,
            event="metrics_refresh_failed",
            component="observability",
            error_code="DEPENDENCY_UNAVAILABLE",
            exception=exc,
            safe_fields={"trace_id": get_trace_id(), "operation": "refresh_metrics"},
        )
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
