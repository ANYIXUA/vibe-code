from __future__ import annotations

import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

import concurrent.futures
import json
import time
from types import SimpleNamespace

from app.core.config import Settings
from app.services.codeagent_mcp_client import MCPRequest, _CodeAgentMCPClient
from app.services.codeagent_mcp_tools import bound_mcp_result_payload, list_mcp_tools, mcp_tool_result_to_dict


def test_mcp_queue_full_returns_backpressure_without_blocking(monkeypatch) -> None:
    client = _CodeAgentMCPClient(max_pending_calls=1, call_timeout_seconds=1)
    monkeypatch.setattr(client, "_ensure_started", lambda **kwargs: None)
    client._generation = 1
    client._requests.put_nowait(
        MCPRequest(
            tool_name="occupied",
            payload={},
            future=concurrent.futures.Future(),
            deadline=time.monotonic() + 10,
            generation=1,
        )
    )

    started = time.perf_counter()
    result = client.call_tool("search_code", {"query": "Index"})

    assert time.perf_counter() - started < 0.2
    assert result.status == "failed"
    assert result.result["data"]["error_code"] == "mcp_backpressure"
    assert client.health_snapshot()["backpressure_count"] == 1
    assert client.health_snapshot()["queue_depth"] == 1
    assert "payload" not in client.health_snapshot()
    assert "query" not in str(client.health_snapshot())


def test_mcp_result_boundary_redacts_secrets_and_truncates_large_payload() -> None:
    payload = {
        "status": "success",
        "summary": "Authorization: Bearer summary-secret-token",
        "api_key": "super-secret-key",
        "metadata": {"access_token": "nested-secret-token"},
        "items": [{"value": "x" * 2000} for _ in range(20)],
    }

    bounded = bound_mcp_result_payload(payload, max_bytes=512)
    encoded = str(bounded)

    assert "super-secret-key" not in encoded
    assert "summary-secret-token" not in encoded
    assert "nested-secret-token" not in encoded
    assert bounded["result_truncated"] is True
    assert bounded["original_bytes"] > 512
    assert bounded["item_count"] == 20
    assert bounded["pagination_ref"].startswith("sha256:")
    assert len(json.dumps(bounded, ensure_ascii=False).encode("utf-8")) <= 512
    assert all(tool.max_result_bytes > 0 for tool in list_mcp_tools())


def test_mcp_client_keeps_a_private_archive_for_governed_calls(monkeypatch) -> None:
    client = _CodeAgentMCPClient(max_result_bytes=512)
    monkeypatch.setattr(client, "_ensure_started", lambda **kwargs: None)
    body = {"tool_name": "search_code", "status": "success", "result": {
        "details": "retained diagnostic " + "x" * 1000,
        "raw": "internal-provider-value",
        "summary": "contains internal-provider-value",
    }}

    def complete(request):
        request.future.set_result(SimpleNamespace(content=[SimpleNamespace(text=json.dumps(body))]))

    monkeypatch.setattr(client._requests, "put_nowait", complete)
    result = client.call_tool("search_code", {}, retain_archive=True)

    assert result.result["result_truncated"] is True
    archive = json.loads(result.archived_result)
    assert archive["details"].startswith("retained diagnostic ")
    assert "internal-provider-value" not in result.archived_result
    assert "archived_result" not in mcp_tool_result_to_dict(result)
    assert client.call_tool("search_code", {}).archived_result is None


def test_sandbox_command_archive_stays_out_of_inline_mcp_result(monkeypatch) -> None:
    from app.services import codeagent_mcp_tools as tools

    full_stdout = "head\n" + "x" * 2000 + "\nimportant middle line\n" + "x" * 2000 + "\ntail"
    monkeypatch.setattr(tools, "_parse_sandbox_execution_context", lambda value: value)
    monkeypatch.setattr(tools, "execute_sandbox_tool", lambda *args, **kwargs: {
        "status": "failed", "error_code": "sandbox_command_failed", "output_truncated": True,
        "stdout": "head\n...\ntail", tools.CAPTURED_COMMAND_OUTPUT: (full_stdout, ""),
    })
    result = tools.execute_mcp_tool("run_test", {tools.CODEAGENT_EXECUTION_CONTEXT_KEY: {}})
    wire = mcp_tool_result_to_dict(result, include_archive=True)

    assert result.result["stdout"] == "head\n...\ntail"
    assert tools.CAPTURED_COMMAND_OUTPUT not in result.result
    assert "archived_result" not in mcp_tool_result_to_dict(result)
    assert json.loads(wire["archived_result"])["stdout"] == full_stdout

    client = _CodeAgentMCPClient(max_result_bytes=512)
    monkeypatch.setattr(client, "_ensure_started", lambda **kwargs: None)
    monkeypatch.setattr(client._requests, "put_nowait", lambda request: request.future.set_result(
        SimpleNamespace(content=[SimpleNamespace(text=json.dumps(wire))]),
    ))
    received = client.call_tool("run_test", {}, retain_archive=True)
    assert "important middle line" not in received.result["stdout"]
    assert json.loads(received.archived_result)["stdout"] == full_stdout


def test_mcp_result_boundary_keeps_metadata_within_smallest_supported_limit() -> None:
    bounded = bound_mcp_result_payload(
        {
            "status": "success",
            "summary": "s" * 2000,
            "items": [{"value": "x" * 2000}],
        },
        max_bytes=256,
    )

    assert bounded["result_truncated"] is True
    assert len(json.dumps(bounded, ensure_ascii=False).encode("utf-8")) <= 256


def test_settings_expose_mcp_lifecycle_limits() -> None:
    settings = Settings(
        codeagent_mcp_max_pending_calls=7,
        codeagent_mcp_call_timeout_seconds=20,
        codeagent_sandbox_timeout_seconds=5,
        codeagent_mcp_startup_timeout_seconds=4,
        codeagent_mcp_max_result_bytes=4096,
    )

    assert settings.codeagent_mcp_max_pending_calls == 7
    assert settings.codeagent_mcp_call_timeout_seconds == 20
    assert settings.codeagent_mcp_startup_timeout_seconds == 4
    assert settings.codeagent_mcp_max_result_bytes == 4096
