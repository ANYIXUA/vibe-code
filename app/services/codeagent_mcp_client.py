from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import json
import os
import queue
import sys
import threading
from pathlib import Path
from typing import Any

from app.services.codeagent_mcp_tools import MCPToolResult


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CALL_TIMEOUT_SECONDS = 90
STARTUP_TIMEOUT_SECONDS = 30

_Request = tuple[str, dict[str, object], concurrent.futures.Future[Any]] | None


def mcp_server_environment() -> dict[str, str]:
    """Preserve the parent environment, including the Golden offline guard."""
    return dict(os.environ)


class _CodeAgentMCPClient:
    """复用一个 stdio MCP 会话，避免每次工具调用都启动子进程。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._requests: queue.Queue[_Request] = queue.Queue()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._startup_error: BaseException | None = None

    def call_tool(self, tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        try:
            self._ensure_started()
        except Exception as exc:
            return _failed_result(tool_name, payload, f"MCP service startup failed: {exc}", type(exc).__name__)

        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._requests.put((tool_name, dict(payload), future))
        try:
            response = future.result(timeout=CALL_TIMEOUT_SECONDS)
        except Exception as exc:
            return _failed_result(tool_name, payload, f"MCP service call failed: {exc}", type(exc).__name__)

        if response.isError:
            return _failed_result(tool_name, payload, "MCP tool returned an error.")

        parsed = _parse_text_result(response.content)
        if parsed is None:
            return _failed_result(tool_name, payload, "MCP tool returned an unreadable response.")

        return MCPToolResult(
            tool_name=str(parsed.get("tool_name") or tool_name),
            payload=dict(parsed.get("payload") or payload),
            status=str(parsed.get("status") or "failed"),
            result=dict(parsed.get("result") or {}),
        )

    def close(self) -> None:
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                self._requests.put(None)
                thread.join(timeout=5)
            self._thread = None
            self._startup_error = None
            self._ready.clear()
            self._requests = queue.Queue()

    def _ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._ready.is_set():
                if self._startup_error is None:
                    return

            self._requests = queue.Queue()
            self._ready.clear()
            self._startup_error = None
            self._thread = threading.Thread(target=self._run_worker, name="codeagent-mcp-client", daemon=True)
            self._thread.start()

        if not self._ready.wait(timeout=STARTUP_TIMEOUT_SECONDS):
            self.close()
            raise TimeoutError("CodeAgent MCP server did not initialize in time.")
        if self._startup_error is not None:
            error = self._startup_error
            self.close()
            raise RuntimeError(error)

    def _run_worker(self) -> None:
        try:
            asyncio.run(self._worker_async())
        except BaseException as exc:
            self._startup_error = exc
            self._ready.set()

    async def _worker_async(self) -> None:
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
                self._ready.set()
                while True:
                    try:
                        request = self._requests.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.01)
                        continue
                    if request is None:
                        return
                    tool_name, payload, future = request
                    if not future.set_running_or_notify_cancel():
                        continue
                    try:
                        response = await session.call_tool(tool_name, payload)
                    except Exception as exc:
                        future.set_exception(exc)
                    else:
                        future.set_result(response)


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
) -> MCPToolResult:
    data = {"error_type": error_type} if error_type else {}
    return MCPToolResult(
        tool_name=tool_name,
        payload=payload,
        status="failed",
        result={"status": "failed", "summary": summary, "data": data},
    )


_CLIENT = _CodeAgentMCPClient()
atexit.register(_CLIENT.close)


def call_codeagent_mcp_tool(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
    return _CLIENT.call_tool(tool_name, payload)


def close_codeagent_mcp_client() -> None:
    _CLIENT.close()
