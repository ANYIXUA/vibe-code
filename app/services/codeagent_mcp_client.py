from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import queue
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, asdict, replace
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.runtime import RuntimeContextNotBound, get_runtime
from app.core.observability import (
    record_mcp_backpressure,
    record_mcp_call_duration,
    record_mcp_call_timeout,
    record_mcp_queue_depth,
    record_mcp_result_truncation,
    record_mcp_session_restart,
    record_mcp_stale_result,
    record_mcp_startup_timeout,
)
from app.services.codeagent_mcp_tools import (
    CODEAGENT_MCP_DEADLINE_KEY,
    DEADLINE_TOOL_NAMES,
    MCPToolResult,
    SANDBOX_TOOL_NAMES,
    archive_tool_result,
    bound_mcp_result_payload,
    get_mcp_tool_definition,
)
from app.services.model_governance import MODEL_CONTEXT_TRANSPORT_KEY, current_model_context


PROJECT_ROOT = Path(__file__).resolve().parents[2]


SessionContextFactory = Callable[[], AbstractAsyncContextManager[Any]]


@dataclass(frozen=True)
class MCPRequest:
    tool_name: str
    payload: dict[str, object]
    future: concurrent.futures.Future[Any]
    deadline: float
    generation: int


class MCPCallTimeoutError(TimeoutError):
    """当前 MCP 调用已超过绝对截止时间。"""


class MCPGenerationExpiredError(RuntimeError):
    """排队请求所属的会话代次已经失效。"""


_Request = MCPRequest | None


# 复制父进程环境，使 MCP 子进程继承离线评测等运行约束。
def mcp_server_environment() -> dict[str, str]:
    """保留父进程环境，包括 Golden 离线评测约束。"""
    return dict(os.environ)


# 启动 stdio MCP 子进程并初始化会话，在退出上下文时关闭连接。
@asynccontextmanager
async def _default_session_context() -> AsyncIterator[Any]:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    # 所有真实工具调用必须经由这个 MCP 子进程，工作流层不再直接调用本地工具函数。
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp.codeagent_server"],
        cwd=PROJECT_ROOT,
        env=mcp_server_environment(),
    )
    async with stdio_client(server) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            yield session


class _CodeAgentMCPClient:
    """复用 stdio MCP 会话，并在单调用卡死时隔离和重建会话。"""

    # 校验队列容量与超时配置，初始化后台会话线程和运行指标。
    def __init__(
        self,
        *,
        max_pending_calls: int | None = None,
        call_timeout_seconds: float | None = None,
        startup_timeout_seconds: float | None = None,
        max_result_bytes: int | None = None,
        session_context_factory: SessionContextFactory | None = None,
        settings: Settings | None = None,
    ) -> None:
        active_settings = settings or get_runtime().settings
        self._max_pending_calls = int(
            max_pending_calls
            if max_pending_calls is not None
            else active_settings.codeagent_mcp_max_pending_calls
        )
        self._call_timeout_seconds = float(
            call_timeout_seconds
            if call_timeout_seconds is not None
            else active_settings.codeagent_mcp_call_timeout_seconds
        )
        self._startup_timeout_seconds = float(
            startup_timeout_seconds
            if startup_timeout_seconds is not None
            else active_settings.codeagent_mcp_startup_timeout_seconds
        )
        self._max_result_bytes = int(
            max_result_bytes
            if max_result_bytes is not None
            else active_settings.codeagent_mcp_max_result_bytes
        )
        if self._max_pending_calls < 1:
            raise ValueError("max_pending_calls must be positive.")
        if self._call_timeout_seconds <= 0 or self._startup_timeout_seconds <= 0:
            raise ValueError("MCP timeouts must be positive.")
        if self._max_result_bytes < 256:
            raise ValueError("max_result_bytes must be at least 256.")

        self._session_context_factory = session_context_factory or _default_session_context
        self._lock = threading.RLock()
        self._requests: queue.Queue[_Request] = queue.Queue(maxsize=self._max_pending_calls)
        self._ready = threading.Event()
        self._shutdown = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._startup_error: BaseException | None = None
        self._generation = 0
        self._restart_count = 0
        self._backpressure_count = 0
        self._startup_timeout_count = 0
        self._call_timeout_count = 0
        self._stale_result_count = 0
        self._result_truncation_count = 0

    # 将调用放入有界队列，等待截止时间内的结果并统一解析、脱敏和限长。
    def call_tool(self, tool_name: str, payload: dict[str, object], *, retain_archive: bool = False) -> MCPToolResult:
        context = current_model_context()
        # 启动、排队和工具 I/O 共享预算；调用方普通参数不得扩大内部截止时间。
        deadline = time.monotonic() + self._call_timeout_seconds
        if context.deadline is not None:
            deadline = min(deadline, context.deadline)
        if deadline <= time.monotonic():
            return _failed_result(tool_name, payload, "MCP call deadline expired before startup.",
                                  error_code="mcp_call_timeout")
        wire_payload = {key: value for key, value in payload.items()
                        if key not in {MODEL_CONTEXT_TRANSPORT_KEY, CODEAGENT_MCP_DEADLINE_KEY}}
        if context.task_id:
            settings = get_runtime().settings
            context = replace(context, deadline=deadline,
                task_token_budget=context.task_token_budget if context.task_token_budget is not None else settings.model_task_token_budget,
                task_cost_budget=context.task_cost_budget if context.task_cost_budget is not None else settings.model_task_cost_budget)
            wire_payload[MODEL_CONTEXT_TRANSPORT_KEY] = asdict(context)
        try:
            self._ensure_started(deadline=deadline)
        except MCPCallTimeoutError as exc:
            return _failed_result(tool_name, payload, str(exc), type(exc).__name__,
                                  error_code="mcp_call_timeout")
        except Exception as exc:
            return _failed_result(
                tool_name,
                payload,
                f"MCP service startup failed: {exc}",
                type(exc).__name__,
                error_code="mcp_startup_failed",
            )

        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        with self._lock:
            generation = self._generation
        # 请求入队前确定绝对截止时间，排队等待也会消耗同一份调用预算。
        request = MCPRequest(
            tool_name=tool_name,
            payload=wire_payload,
            future=future,
            deadline=deadline,
            generation=generation,
        )
        try:
            # 有界队列已满时立即拒绝，避免调用线程无限堆积待处理请求。
            self._requests.put_nowait(request)
        except queue.Full:
            with self._lock:
                self._backpressure_count += 1
            record_mcp_backpressure()
            record_mcp_queue_depth(self._requests.qsize())
            return _failed_result(
                tool_name,
                payload,
                "MCP request queue is full; retry after current calls finish.",
                "MCPBackpressureError",
                error_code="mcp_backpressure",
            )
        record_mcp_queue_depth(self._requests.qsize())

        # 工作线程负责真正的截止时间和取消；此额外等待余量仅用于识别工作线程失去响应。
        wait_timeout = max(0, deadline - time.monotonic()) + min(self._startup_timeout_seconds, 1.0)
        try:
            response = future.result(timeout=wait_timeout)
        except MCPCallTimeoutError as exc:
            return _failed_result(
                tool_name,
                payload,
                f"MCP service call failed: {exc}",
                type(exc).__name__,
                error_code="mcp_call_timeout",
            )
        except MCPGenerationExpiredError as exc:
            return _failed_result(
                tool_name,
                payload,
                f"MCP service call failed: {exc}",
                type(exc).__name__,
                error_code="mcp_generation_expired",
            )
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            return _failed_result(
                tool_name,
                payload,
                "MCP service call failed: worker did not acknowledge the call deadline.",
                type(exc).__name__,
                error_code="mcp_call_timeout",
            )
        except Exception as exc:
            return _failed_result(
                tool_name,
                payload,
                f"MCP service call failed: {exc}",
                type(exc).__name__,
                error_code="mcp_call_failed",
            )

        if bool(getattr(response, "isError", False)):
            return _failed_result(
                tool_name,
                payload,
                "MCP tool returned an error.",
                error_code="mcp_tool_error",
            )

        parsed = _parse_text_result(list(getattr(response, "content", [])))
        if parsed is None:
            return _failed_result(
                tool_name,
                payload,
                "MCP tool returned an unreadable response.",
                error_code="mcp_unreadable_response",
            )

        result = dict(parsed.get("result") or {})
        definition = get_mcp_tool_definition(tool_name)
        tool_limit = definition.max_result_bytes if definition is not None else self._max_result_bytes
        bounded = bound_mcp_result_payload(
            result,
            max_bytes=min(tool_limit, self._max_result_bytes),
        )
        if bounded.get("result_truncated") is True and result.get("result_truncated") is not True:
            with self._lock:
                self._result_truncation_count += 1
            record_mcp_result_truncation(tool_name)

        public_payload = dict(parsed.get('payload') or payload)
        public_payload.pop(MODEL_CONTEXT_TRANSPORT_KEY, None)
        public_payload.pop(CODEAGENT_MCP_DEADLINE_KEY, None)
        archived_result = None
        if retain_archive:
            captured = parsed.get("archived_result")
            if tool_name in SANDBOX_TOOL_NAMES and isinstance(captured, str):
                archived_result = captured
            elif bounded.get("result_truncated") is True:
                archived_result = archive_tool_result(result)
        return MCPToolResult(
            tool_name=str(parsed.get("tool_name") or tool_name),
            payload=public_payload,
            status=("failed" if bounded.get("error_code") == "repository_output_budget"
                    else str(parsed.get("status") or "failed")),
            result=bounded,
            archived_result=archived_result,
        )

    # 读取线程、队列、会话代次和异常计数，供运行健康检查使用。
    def health_snapshot(self) -> dict[str, object]:
        """仅返回运行状态，不包含请求和结果的载荷。"""
        with self._lock:
            thread_alive = self._thread is not None and self._thread.is_alive()
            return {
                "healthy": bool(
                    thread_alive
                    and self._ready.is_set()
                    and self._startup_error is None
                    and not self._shutdown.is_set()
                ),
                "queue_depth": self._requests.qsize(),
                "max_pending_calls": self._max_pending_calls,
                "generation": self._generation,
                "restart_count": self._restart_count,
                "backpressure_count": self._backpressure_count,
                "startup_timeout_count": self._startup_timeout_count,
                "call_timeout_count": self._call_timeout_count,
                "stale_result_count": self._stale_result_count,
                "result_truncation_count": self._result_truncation_count,
            }

    # 通知并取消后台工作任务，最多等待线程五秒，再重置客户端引用和队列状态。
    def close(self) -> None:
        with self._lock:
            thread = self._thread
            loop = self._loop
            worker_task = self._worker_task
            self._shutdown.set()
            self._ready.clear()
            if thread is not None and thread.is_alive():
                try:
                    self._requests.put_nowait(None)
                except queue.Full:
                    pass
                if loop is not None and worker_task is not None:
                    loop.call_soon_threadsafe(worker_task.cancel)
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        with self._lock:
            self._thread = None
            self._startup_error = None
            self._requests = queue.Queue(maxsize=self._max_pending_calls)
            record_mcp_queue_depth(0)

    # 按需启动后台线程，并在启动超时或初始化失败时反馈异常。
    def _ensure_started(self, *, deadline: float | None = None) -> None:
        with self._lock:
            thread_alive = self._thread is not None and self._thread.is_alive()
            if not thread_alive:
                self._requests = queue.Queue(maxsize=self._max_pending_calls)
                self._ready.clear()
                self._shutdown.clear()
                self._startup_error = None
                self._thread = threading.Thread(
                    target=self._run_worker,
                    name="codeagent-mcp-client",
                    daemon=True,
                )
                self._thread.start()

        wait_seconds = self._startup_timeout_seconds
        call_deadline_limited = False
        if deadline is not None:
            remaining = max(0, deadline - time.monotonic())
            call_deadline_limited = remaining <= wait_seconds
            wait_seconds = min(wait_seconds, remaining)
        if not self._ready.wait(timeout=wait_seconds):
            with self._lock:
                self._startup_timeout_count += 1
            record_mcp_startup_timeout()
            self.close()
            # 按实际限制等待的预算分类，避免线程等待与时钟读数的边界精度差异。
            if call_deadline_limited or (deadline is not None and time.monotonic() >= deadline):
                raise MCPCallTimeoutError("MCP call deadline expired during startup.")
            raise TimeoutError("CodeAgent MCP server did not initialize in time.")
        with self._lock:
            error = self._startup_error
        if error is not None:
            raise RuntimeError(error)

    # 为后台线程创建事件循环，保存启动异常以唤醒等待方。
    def _run_worker(self) -> None:
        # 绑定事件循环和工作任务，退出时清理线程共享的运行句柄。
        async def run() -> None:
            with self._lock:
                self._loop = asyncio.get_running_loop()
                current_task = asyncio.current_task()
                assert current_task is not None
                self._worker_task = current_task
            try:
                await self._worker_async()
            finally:
                with self._lock:
                    self._worker_task = None
                    self._loop = None

        try:
            asyncio.run(run())
        except BaseException as exc:
            with self._lock:
                if not self._shutdown.is_set():
                    self._startup_error = exc
                    self._ready.set()

    # 按会话代次处理队列；工具超时导致会话失效时重新建立连接。
    async def _worker_async(self) -> None:
        while not self._shutdown.is_set():
            # 离开上下文会关闭旧连接；完成旧会话收尾后才进入下一代会话。
            async with self._session_context_factory() as session:
                with self._lock:
                    self._generation += 1
                    generation = self._generation
                    self._startup_error = None
                    self._ready.set()
                restart = await self._serve_session(session, generation)
            if self._shutdown.is_set() or not restart:
                return

    # 检查请求代次与剩余预算，执行工具并在超时时取消调用、触发重建。
    async def _serve_session(self, session: Any, generation: int) -> bool:
        while not self._shutdown.is_set():
            try:
                request = self._requests.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.01)
                continue
            record_mcp_queue_depth(self._requests.qsize())
            if request is None:
                return False
            if not request.future.set_running_or_notify_cancel():
                continue
            # 旧代次请求不能在重建后的会话继续执行，避免重试跨越失效边界。
            if request.generation != generation:
                request.future.set_exception(
                    MCPGenerationExpiredError(
                        f"MCP session generation {request.generation} was replaced by {generation}."
                    )
                )
                continue

            remaining = request.deadline - time.monotonic()
            if remaining <= 0:
                self._record_call_timeout(request.tool_name)
                record_mcp_call_duration(request.tool_name, "timeout", 0.0)
                request.future.set_exception(MCPCallTimeoutError("MCP call deadline expired in queue."))
                continue

            started_at = time.perf_counter()
            call_payload = dict(request.payload)
            if request.tool_name in DEADLINE_TOOL_NAMES:
                # 沙盒与研究检索都消费同一截止时间，服务端不能重新获得完整预算。
                call_payload[CODEAGENT_MCP_DEADLINE_KEY] = request.deadline
            call_task = asyncio.create_task(session.call_tool(request.tool_name, call_payload))
            try:
                # shield 让超时返回不依赖工具的取消响应；随后显式取消并消费迟到结果。
                response = await asyncio.wait_for(asyncio.shield(call_task), timeout=remaining)
            except asyncio.CancelledError:
                call_task.cancel()
                call_task.add_done_callback(self._discard_canceled_task)
                raise
            except asyncio.TimeoutError:
                duration = time.perf_counter() - started_at
                # 先停止使用当前会话，再取消调用；下一轮通过上下文退出和重建隔离残留任务。
                self._invalidate_generation_for_timeout(request.tool_name)
                call_task.cancel()
                call_task.add_done_callback(self._consume_stale_task)
                record_mcp_call_duration(request.tool_name, "timeout", duration)
                request.future.set_exception(
                    MCPCallTimeoutError(
                        f"MCP call exceeded {self._call_timeout_seconds:g} seconds."
                    )
                )
                return True
            except Exception as exc:
                record_mcp_call_duration(
                    request.tool_name,
                    "failed",
                    time.perf_counter() - started_at,
                )
                request.future.set_exception(exc)
            else:
                record_mcp_call_duration(
                    request.tool_name,
                    "success",
                    time.perf_counter() - started_at,
                )
                request.future.set_result(response)
        return False

    # 更新调用超时计数，并记录对应工具的监控指标。
    def _record_call_timeout(self, tool_name: str) -> None:
        with self._lock:
            self._call_timeout_count += 1
        record_mcp_call_timeout(tool_name)

    # 标记当前会话不再就绪，并累计超时及重启指标。
    def _invalidate_generation_for_timeout(self, tool_name: str) -> None:
        with self._lock:
            self._call_timeout_count += 1
            self._restart_count += 1
            self._ready.clear()
        record_mcp_call_timeout(tool_name)
        record_mcp_session_restart()

    # 回收失效会话的迟到结果或异常，并记录丢弃数量。
    def _consume_stale_task(self, task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        try:
            task.result()
        except BaseException:
            pass
        with self._lock:
            self._stale_result_count += 1
        record_mcp_stale_result()

    # 消费取消后残留任务的异常，避免未读取异常警告。
    @staticmethod
    def _discard_canceled_task(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        try:
            task.result()
        except BaseException:
            pass


# 从 MCP 文本内容块中寻找可解析的 JSON 对象结果。
def _parse_text_result(content: list[Any]) -> dict[str, Any] | None:
    for item in content:
        text = getattr(item, "text", None)
        if not isinstance(text, str):
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


# 构造统一的 MCP 失败响应，附带错误类型与可选错误码。
def _failed_result(
    tool_name: str,
    payload: dict[str, object],
    summary: str,
    error_type: str | None = None,
    *,
    error_code: str | None = None,
) -> MCPToolResult:
    data: dict[str, object] = {}
    if error_type:
        data["error_type"] = error_type
    if error_code:
        data["error_code"] = error_code
    return MCPToolResult(
        tool_name=tool_name,
        payload=payload,
        status="failed",
        result={"status": "failed", "summary": summary, "data": data},
    )


_MCP_CLIENT_RESOURCE_NAME = "codeagent_mcp_client"


# 从当前运行时资源容器取得或创建 MCP 客户端。
def _get_codeagent_mcp_client() -> _CodeAgentMCPClient:
    runtime = get_runtime()
    return runtime.get_or_create_managed_resource(
        _MCP_CLIENT_RESOURCE_NAME,
        lambda: _CodeAgentMCPClient(settings=runtime.settings),
    )


# 通过当前运行时持有的 MCP 客户端发起工具调用。
def call_codeagent_mcp_tool(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
    return _get_codeagent_mcp_client().call_tool(
        tool_name, payload, retain_archive=current_model_context().tool_call_id is not None,
    )


# 获取当前运行时 MCP 客户端的健康状态快照。
def codeagent_mcp_health_snapshot() -> dict[str, object]:
    return _get_codeagent_mcp_client().health_snapshot()


# 关闭当前运行时拥有的客户端；未绑定运行时时直接返回。
def close_codeagent_mcp_client() -> None:
    try:
        get_runtime().close_managed_resource(_MCP_CLIENT_RESOURCE_NAME)
    except RuntimeContextNotBound:
        # 运行时接管资源所有权前，这里负责关闭进程级共享客户端。
        # 当前没有绑定运行时时，此兼容入口没有归属明确的客户端可关闭。
        return
