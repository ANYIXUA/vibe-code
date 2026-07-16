import json
from pathlib import Path

from app.api.routes.code_agent import format_sse_event, router


def test_format_sse_event_serializes_named_event() -> None:
    payload = {"event": "intent_recognized", "message": "Intent recognized."}

    text = format_sse_event(payload)

    assert text.startswith("event: intent_recognized\n")
    assert "\ndata: " in text
    assert text.endswith("\n\n")
    assert json.loads(text.split("data: ", 1)[1]) == payload


def test_legacy_direct_stream_endpoint_is_not_registered() -> None:
    paths = {route.path for route in router.routes}

    assert "/tasks/stream" not in paths


def test_console_stream_client_uses_authorization_header_not_query_token() -> None:
    source = Path("frontend/console/src/App.jsx").read_text(encoding="utf-8")

    assert "EventSource" not in source
    assert "Authorization" in source
    assert "response.body.getReader" in source
    assert "URLSearchParams({ token" not in source
    assert "tasks/stream?token" not in source
    assert "tasks/stream" not in source


def test_console_does_not_abort_normally_finished_sse_streams() -> None:
    source = Path("frontend/console/src/App.jsx").read_text(encoding="utf-8")

    completed_block = source.split('if (payload.event === "completed")', 1)[1].split(
        'if (payload.event === "failed")',
        1,
    )[0]
    failed_block = source.split('if (payload.event === "failed")', 1)[1].split(
        "function handleStreamError",
        1,
    )[0]

    assert "function cancelActiveStream" in source
    assert "function finishActiveStream" in source
    assert "activeStream.current.abort()" in source
    assert "finishActiveStream()" in completed_block
    assert "finishActiveStream()" in failed_block
    assert "cancelActiveStream()" not in completed_block
    assert "cancelActiveStream()" not in failed_block


def test_console_exposes_real_troubleshooting_workbench() -> None:
    html = Path("app/static/console/index.html").read_text(encoding="utf-8")
    app_source = Path("frontend/console/src/App.jsx").read_text(encoding="utf-8")

    assert "CodeAgent 研发排障工作台" in html
    assert '<div id="root">' in html
    assert "生产补齐模拟" not in app_source
    assert "SANDBOX_CONTROLS" not in app_source
    assert "autoStartTaskStream" in app_source
    assert "DeepResearch 证据" in app_source
    assert "RBAC" in app_source
    assert "Agent Profile" in app_source
    assert "/api/v1/code-agent/agents" in app_source
    assert "selectedAgentName" in app_source
    assert "events/stream" in app_source


def test_console_frontend_is_react_vite_app() -> None:
    package_json = Path("frontend/console/package.json").read_text(encoding="utf-8")
    entry = Path("frontend/console/src/main.jsx").read_text(encoding="utf-8")
    app_source = Path("frontend/console/src/App.jsx").read_text(encoding="utf-8")

    assert '"react"' in package_json
    assert '"vite"' in package_json
    assert "createRoot" in entry
    assert "useState" in app_source
    assert "useEffect" in app_source


def test_console_confirmation_is_authorized_idempotent_and_hides_internal_reasoning() -> None:
    source = Path("frontend/console/src/App.jsx").read_text(encoding="utf-8")

    assert "createTaskPresentation" in source
    assert "pendingConfirmation" in source
    assert "handleConfirmation" in source
    assert "confirmationSubmitting" in source
    assert "`/api/v1/code-agent/tasks/${activeTask.task_id}/confirm`" in source
    assert 'handleConfirmation("approve")' in source
    assert 'handleConfirmation("reject")' in source
    assert "批准执行" in source
    assert "拒绝操作" in source
    assert "disabled={confirmationSubmitting" in source
    assert "Authorization" in source

    timeline_block = source.split("function TimelineItem", 1)[1].split(
        "function EvidenceSummary",
        1,
    )[0]
    assert "safeJson(payload)" not in timeline_block
    assert "chain_of_thought" not in timeline_block
    assert "confirmation_token" not in timeline_block
