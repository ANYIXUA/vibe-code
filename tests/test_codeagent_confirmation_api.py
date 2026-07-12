from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from app.api.routes.code_agent import ConfirmToolCallRequest, confirm_codeagent_tool_call, router
from app.services.codeagent_confirmation import (
    create_confirmation_token,
    hash_confirmation_token,
    issue_confirmation_token,
)
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_gateway import ToolCallContext, ToolCallRequest, ToolPolicyGateway

from test_codeagent_confirmation import _make_test_db, _make_waiting_call


def test_approve_confirmation_is_one_time_and_requeues_task(monkeypatch) -> None:
    _, db = _make_test_db()
    task, call = _make_waiting_call(db)
    secret = "s" * 32
    now = datetime.now(timezone.utc)
    token = create_confirmation_token(call, secret, 300, now=now)
    call.confirmation_token_hash = hash_confirmation_token(token)
    call.confirmation_expires_at = datetime.fromtimestamp(
        validate_exp(token), tz=timezone.utc
    )
    task.status = "waiting_confirmation"
    db.commit()
    queued: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "app.api.routes.code_agent.enqueue_codeagent_task",
        lambda task_id, reason: queued.append((task_id, reason)) or "2-0",
    )
    monkeypatch.setattr("app.api.routes.code_agent.get_settings", lambda: type("S", (), {
        "codeagent_confirmation_secret": secret,
    })())
    current_user = {
        "username": "alice",
        "role": "developer",
        "tenant_id": "tenant-a",
        "permission_tags": ["public", "runtime:read"],
    }

    response = confirm_codeagent_tool_call(
        task.id,
        ConfirmToolCallRequest(
            tool_call_id=call.tool_call_id,
            decision="approve",
            confirmation_token=token,
        ),
        current_user=current_user,
        db=db,
    )

    assert response["status"] == "approved"
    assert task.status == "queued"
    assert task.next_retry_at is not None
    assert call.status == "approved"
    assert call.confirmation_token_hash is None
    assert queued == [(task.id, "human_confirmation_approved")]
    with pytest.raises(HTTPException) as exc:
        confirm_codeagent_tool_call(
            task.id,
            ConfirmToolCallRequest(
                tool_call_id=call.tool_call_id,
                decision="approve",
                confirmation_token=token,
            ),
            current_user=current_user,
            db=db,
        )
    assert exc.value.status_code == 409


def test_confirmation_route_is_registered_as_post() -> None:
    route = next(route for route in router.routes if route.path == "/tasks/{task_id}/confirm")

    assert "POST" in route.methods


def validate_exp(token: str) -> int:
    import base64
    import json

    payload = token.split(".")[0]
    payload += "=" * (-len(payload) % 4)
    return int(json.loads(base64.urlsafe_b64decode(payload))["expires_at"])


def test_rejected_confirmation_is_observed_without_reasking_or_execution(monkeypatch) -> None:
    _, db = _make_test_db()
    task, call = _make_waiting_call(db)
    secret = "s" * 32
    token = issue_confirmation_token(db, call, secret, 300)
    task.status = "waiting_confirmation"
    db.commit()
    monkeypatch.setattr(
        "app.api.routes.code_agent.enqueue_codeagent_task",
        lambda task_id, reason: "3-0",
    )
    monkeypatch.setattr(
        "app.api.routes.code_agent.get_settings",
        lambda: type("S", (), {"codeagent_confirmation_secret": secret})(),
    )
    current_user = {
        "username": "alice",
        "role": "developer",
        "tenant_id": "tenant-a",
        "permission_tags": ["public", "runtime:read"],
    }

    response = confirm_codeagent_tool_call(
        task.id,
        ConfirmToolCallRequest(
            tool_call_id=call.tool_call_id,
            decision="reject",
            confirmation_token=token,
        ),
        current_user=current_user,
        db=db,
    )
    mcp_calls: list[str] = []
    gateway = ToolPolicyGateway(
        db=db,
        mcp_call=lambda name, args: (
            mcp_calls.append(name)
            or MCPToolResult(name, args, "success", {"summary": "must not execute"})
        ),
    )
    observation = gateway.execute(
        ToolCallRequest(
            tool_call_id=call.tool_call_id,
            context=ToolCallContext(
                task_id=task.id,
                session_id=task.session_id,
                tenant_id=task.tenant_id,
                permission_tags=tuple(task.permission_tags),
                requested_by=task.requested_by,
                user_role="developer",
                agent_name=task.agent_name,
            ),
            tool_name=call.tool_name,
            arguments=dict(call.normalized_arguments),
        )
    )

    assert response["status"] == "canceled"
    assert observation.error_code == "HUMAN_REJECTED_TOOL_CALL"
    assert observation.requires_human_confirm is False
    assert mcp_calls == []


@pytest.mark.parametrize(
    "boundary_user",
    [
        {
            "username": "alice",
            "role": "developer",
            "tenant_id": "tenant-b",
            "permission_tags": ["public", "runtime:read"],
        },
        {
            "username": "alice",
            "role": "developer",
            "tenant_id": "tenant-a",
            "permission_tags": ["public"],
        },
    ],
)
def test_confirmation_api_enforces_tenant_and_permission_tag_boundaries(
    monkeypatch,
    boundary_user,
) -> None:
    _, db = _make_test_db()
    task, call = _make_waiting_call(db)
    secret = "s" * 32
    token = issue_confirmation_token(db, call, secret, 300)
    task.status = "waiting_confirmation"
    db.commit()
    monkeypatch.setattr(
        "app.api.routes.code_agent.get_settings",
        lambda: type("S", (), {"codeagent_confirmation_secret": secret})(),
    )

    with pytest.raises(HTTPException) as exc:
        confirm_codeagent_tool_call(
            task.id,
            ConfirmToolCallRequest(
                tool_call_id=call.tool_call_id,
                decision="approve",
                confirmation_token=token,
            ),
            current_user=boundary_user,
            db=db,
        )

    assert exc.value.status_code in {403, 404}
    assert call.status == "waiting_confirmation"
