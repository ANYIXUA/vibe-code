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
    MCPToolResult,
    SANDBOX_TOOL_NAMES,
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
    """The active MCP call exceeded its absolute deadline."""


class MCPGenerationExpiredError(RuntimeError):
    """A queued request belongs to a session generation that was invalidated."""


_Request = MCPRequest | None


def mcp_server_environment() -> dict[str, str]:
    """Preserve the parent environment, including the Golden offline guard."""
    return dict(os.environ)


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

    def call_tool(self, tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        context = current_model_context()
        wire_payload = {key: value for key, value in payload.items() if key != MODEL_CONTEXT_TRANSPORT_KEY}
        if context.task_id:
            settings = get_runtime().settings
            context = replace(context,
                task_token_budget=context.task_token_budget if context.task_token_budget is not None else settings.model_task_token_budget,
                task_cost_budget=context.task_cost_budget if context.task_cost_budget is not None else settings.model_task_cost_budget)
            wire_payload[MODEL_CONTEXT_TRANSPORT_KEY] = asdict(context)
        try:
            self._ensure_started()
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
        deadline = time.monotonic() + self._call_timeout_seconds
        if context.deadline is not None:
            deadline = min(deadline, context.deadline)
        request = MCPRequest(
            tool_name=tool_name,
            payload=wire_payload,
            future=future,
            deadline=deadline,
            generation=generation,
        )
        try:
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

        # The worker owns the real deadline and cancellation. This margin only detects a dead worker.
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
        return MCPToolResult(
            tool_name=str(parsed.get("tool_name") or tool_name),
            payload=public_payload,
            status=str(parsed.get("status") or "failed"),
            result=bounded,
        )

    def health_snapshot(self) -> dict[str, object]:
        """Return operational state only; request and result payloads are intentionally excluded."""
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

    def _ensure_started(self) -> None:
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

        if not self._ready.wait(timeout=self._startup_timeout_seconds):
            with self._lock:
                self._startup_timeout_count += 1
            record_mcp_startup_timeout()
            self.close()
            raise TimeoutError("CodeAgent MCP server did not initialize in time.")
        with self._lock:
            error = self._startup_error
        if error is not None:
            raise RuntimeError(error)

    def _run_worker(self) -> None:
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

    async def _worker_async(self) -> None:
        while not self._shutdown.is_set():
            async with self._session_context_factory() as session:
                with self._lock:
                    self._generation += 1
                    generation = self._generation
                    self._startup_error = None
                    self._ready.set()
                restart = await self._serve_session(session, generation)
            if self._shutdown.is_set() or not restart:
                return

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
            if request.tool_name in SANDBOX_TOOL_NAMES:
                call_payload[CODEAGENT_MCP_DEADLINE_KEY] = request.deadline
            call_task = asyncio.create_task(session.call_tool(request.tool_name, call_payload))
            try:
                response = await asyncio.wait_for(asyncio.shield(call_task), timeout=remaining)
            except asyncio.CancelledError:
                call_task.cancel()
                call_task.add_done_callback(self._discard_canceled_task)
                raise
            except asyncio.TimeoutError:
                duration = time.perf_counter() - started_at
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

    def _record_call_timeout(self, tool_name: str) -> None:
        with self._lock:
            self._call_timeout_count += 1
        record_mcp_call_timeout(tool_name)

    def _invalidate_generation_for_timeout(self, tool_name: str) -> None:
        with self._lock:
            self._call_timeout_count += 1
            self._restart_count += 1
            self._ready.clear()
        record_mcp_call_timeout(tool_name)
        record_mcp_session_restart()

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

    @staticmethod
    def _discard_canceled_task(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        try:
            task.result()
        except BaseException:
            pass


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


def _get_codeagent_mcp_client() -> _CodeAgentMCPClient:
    runtime = get_runtime()
    return runtime.get_or_create_managed_resource(
        _MCP_CLIENT_RESOURCE_NAME,
        lambda: _CodeAgentMCPClient(settings=runtime.settings),
    )


def call_codeagent_mcp_tool(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
    return _get_codeagent_mcp_client().call_tool(tool_name, payload)


def codeagent_mcp_health_snapshot() -> dict[str, object]:
    return _get_codeagent_mcp_client().health_snapshot()


def close_codeagent_mcp_client() -> None:
    try:
        get_runtime().close_managed_resource(_MCP_CLIENT_RESOURCE_NAME)
    except RuntimeContextNotBound:
        # Before runtime-scoped ownership there was a process-global client to close.
        # Without a bound runtime there is now no owned client for this compatibility call.
        return
