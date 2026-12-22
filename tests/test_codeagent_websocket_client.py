from pathlib import Path

from app.api.routes.code_agent import router


def test_task_events_use_websocket_and_remove_sse_endpoint() -> None:
    routes = {(type(route).__name__, route.path) for route in router.routes}

    assert ("APIWebSocketRoute", "/tasks/{task_id}/events/ws") in routes
    assert all(path != "/tasks/{task_id}/events/stream" for _, path in routes)
    assert all(path != "/tasks/stream" for _, path in routes)


def test_console_websocket_authenticates_in_first_frame_not_url() -> None:
    source = Path("frontend/console/src/App.jsx").read_text(encoding="utf-8")
    stream_source = Path("frontend/console/src/websocketTaskStream.js").read_text(encoding="utf-8")

    assert "EventSource" not in source
    assert "createWebSocketTaskStream" in source
    assert "new WebSocket" in stream_source
    assert 'JSON.stringify({ type: "authenticate", token })' in stream_source
    assert "/events/ws" in stream_source
    assert "response.body.getReader" not in source
    assert "URLSearchParams({ token" not in source
    assert "?token=" not in source
    assert "/events/stream" not in source


def test_console_closes_websocket_without_reusing_a_superseded_connection() -> None:
    source = Path("frontend/console/src/App.jsx").read_text(encoding="utf-8")
    stream_source = Path("frontend/console/src/websocketTaskStream.js").read_text(encoding="utf-8")

    assert "function cancelActiveStream" in source
    assert "function finishActiveStream" in source
    assert 'socket.cancel("client_cancelled")' in source
    assert "socket !== nextSocket" in stream_source
    assert "AbortController" not in source


def test_console_exposes_real_troubleshooting_workbench() -> None:
    html = Path("app/static/console/index.html").read_text(encoding="utf-8")
    app_source = Path("frontend/console/src/App.jsx").read_text(encoding="utf-8")
    stream_source = Path("frontend/console/src/websocketTaskStream.js").read_text(encoding="utf-8")

    assert "CodeAgent 研发排障工作台" in html
    assert '<div id="root">' in html
    assert "生产补齐模拟" not in app_source
    assert "SANDBOX_CONTROLS" not in app_source
    assert "autoStartTaskStream" in app_source
    assert "researchEvidence" in app_source
    assert "research_evidence" in app_source
    assert "setRoleSummary(body.role || null)" in app_source
    assert "if (!isDomainAllowed(item.domain))" in app_source
    assert 'allowedDomains.has(domain) || roleSummary.name === "admin"' in app_source
    assert "Agent Profile" in app_source
    assert "/api/v1/code-agent/agents" in app_source
    assert "selectedAgentName" in app_source
    assert "events/ws" in stream_source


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
