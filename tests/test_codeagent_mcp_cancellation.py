from __future__ import annotations

import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

from app.services.codeagent_mcp_client import _CodeAgentMCPClient
from app.services.codeagent_mcp_tools import CODEAGENT_MCP_DEADLINE_KEY


def _response(tool_name: str, payload: dict[str, object], summary: str):
    body = {
        "tool_name": tool_name,
        "payload": payload,
        "status": "success",
        "result": {"status": "success", "summary": summary},
    }
    return SimpleNamespace(
        isError=False,
        content=[SimpleNamespace(text=json.dumps(body))],
    )


def test_timeout_cancels_call_restarts_generation_and_next_call_succeeds(monkeypatch) -> None:
    canceled = threading.Event()
    sessions = []
    latencies: list[tuple[str, str, float]] = []
    monkeypatch.setattr(
        "app.services.codeagent_mcp_client.record_mcp_call_duration",
        lambda tool_name, status, duration: latencies.append((tool_name, status, duration)),
    )

    class HungSession:
        async def call_tool(self, tool_name, payload):
            try:
                await asyncio.Future()
            finally:
                canceled.set()

    class HealthySession:
        async def call_tool(self, tool_name, payload):
            return _response(tool_name, payload, "healthy after restart")

    @asynccontextmanager
    async def factory():
        session = HungSession() if not sessions else HealthySession()
        sessions.append(session)
        yield session

    client = _CodeAgentMCPClient(
        max_pending_calls=4,
        call_timeout_seconds=0.05,
        startup_timeout_seconds=1,
        session_context_factory=factory,
    )
    try:
        timed_out = client.call_tool("hung_tool", {})
        healthy = client.call_tool("search_code", {"query": "Index"})
    finally:
        client.close()

    assert timed_out.status == "failed"
    assert timed_out.result["data"]["error_code"] == "mcp_call_timeout"
    assert canceled.wait(1)
    assert healthy.status == "success"
    assert healthy.result["summary"] == "healthy after restart"
    assert client.health_snapshot()["restart_count"] >= 1
    assert client.health_snapshot()["generation"] >= 2
    assert CODEAGENT_MCP_DEADLINE_KEY not in healthy.payload
    assert {item[:2] for item in latencies} == {
        ("hung_tool", "timeout"),
        ("search_code", "success"),
    }


def test_client_injects_absolute_deadline_only_for_sandbox_tools() -> None:
    observed: list[tuple[str, dict[str, object]]] = []

    class RecordingSession:
        async def call_tool(self, tool_name, payload):
            observed.append((tool_name, dict(payload)))
            return _response(tool_name, payload, "recorded")

    @asynccontextmanager
    async def factory():
        yield RecordingSession()

    client = _CodeAgentMCPClient(
        call_timeout_seconds=1,
        startup_timeout_seconds=1,
        session_context_factory=factory,
    )
    try:
        client.call_tool("read_file", {"file_path": "app.py"})
        client.call_tool("error_code_query", {"error_code": "422"})
    finally:
        client.close()

    assert CODEAGENT_MCP_DEADLINE_KEY in observed[0][1]
    assert CODEAGENT_MCP_DEADLINE_KEY not in observed[1][1]


def test_late_result_from_old_generation_cannot_complete_new_future() -> None:
    sessions = []

    class LateSession:
        async def call_tool(self, tool_name, payload):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await asyncio.sleep(0.08)
                return _response(tool_name, payload, "late stale result")

    class HealthySession:
        async def call_tool(self, tool_name, payload):
            return _response(tool_name, payload, "new generation result")

    @asynccontextmanager
    async def factory():
        session = LateSession() if not sessions else HealthySession()
        sessions.append(session)
        yield session

    client = _CodeAgentMCPClient(
        max_pending_calls=4,
        call_timeout_seconds=0.1,
        startup_timeout_seconds=1,
        session_context_factory=factory,
    )
    try:
        old = client.call_tool("late_tool", {})
        new = client.call_tool("search_code", {"query": "fresh"})
        time.sleep(0.12)
        health = client.health_snapshot()
    finally:
        client.close()

    assert old.status == "failed"
    assert new.result["summary"] == "new generation result"
    assert health["stale_result_count"] >= 1


def test_restart_failure_is_reported_without_blocking_followup_call() -> None:
    attempts = 0

    class HungSession:
        async def call_tool(self, tool_name, payload):
            await asyncio.Future()

    @asynccontextmanager
    async def factory():
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            raise RuntimeError("restart failed")
        yield HungSession()

    client = _CodeAgentMCPClient(
        max_pending_calls=2,
        call_timeout_seconds=0.03,
        startup_timeout_seconds=0.2,
        session_context_factory=factory,
    )
    try:
        first = client.call_tool("hung", {})
        second = client.call_tool("search_code", {"query": "x"})
    finally:
        client.close()

    assert first.result["data"]["error_code"] == "mcp_call_timeout"
    assert second.status == "failed"
    assert "startup failed" in second.result["summary"].lower()


def test_startup_timeout_cancels_worker_without_waiting_for_hung_factory() -> None:
    canceled = threading.Event()

    @asynccontextmanager
    async def factory():
        try:
            await asyncio.Future()
        finally:
            canceled.set()
        yield  # pragma: no cover - the startup intentionally never completes

    client = _CodeAgentMCPClient(
        startup_timeout_seconds=0.03,
        call_timeout_seconds=1,
        session_context_factory=factory,
    )
    started = time.perf_counter()
    try:
        result = client.call_tool("search_code", {"query": "x"})
    finally:
        client.close()

    assert time.perf_counter() - started < 0.5
    assert result.result["data"]["error_code"] == "mcp_startup_failed"
    assert canceled.wait(0.5)
    assert client.health_snapshot()["startup_timeout_count"] == 1
