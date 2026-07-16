from __future__ import annotations

import time
from typing import Any

from sqlalchemy.orm import Session

from app.core.observability import record_tool_call
from app.db.models import DEFAULT_PERMISSION_TAGS, DEFAULT_TENANT_ID, AgentToolAuditLog
from app.services.codeagent_tools import get_tool_spec
from app.services.persistence import create_agent_tool_audit_log


def audit_agent_tool_call(
    *,
    db: Session,
    requested_by: str,
    tool_name: str,
    action: str,
    status: str,
    input_summary: dict[str, Any],
    output_summary: dict[str, Any],
    risk_level: str | None = None,
    task_id: str | None = None,
    session_id: str | None = None,
    started_at: float | None = None,
    duration_ms: int | None = None,
    error_message: str | None = None,
    record_metric: bool = True,
    tenant_id: str = DEFAULT_TENANT_ID,
    permission_tags: list[str] | None = None,
    commit: bool = True,
) -> AgentToolAuditLog:
    # 工具注册表是 Agent 的白名单；未注册工具即使被意图路由提到，也只能落 deny 审计。
    spec = get_tool_spec(tool_name)
    mcp_definition = None
    if spec is None:
        # MCP owns the complete runtime catalog, including sandbox coding
        # tools that are intentionally absent from the legacy SQL/tool specs.
        # Import lazily to avoid a module cycle while that catalog is built.
        from app.services.codeagent_mcp_tools import get_mcp_tool_definition

        mcp_definition = get_mcp_tool_definition(tool_name)
    effective_status = status
    effective_output = dict(output_summary)
    if spec is None and mcp_definition is None:
        effective_status = "permission_denied"
        effective_output.setdefault("status", effective_status)
        effective_output.setdefault("summary", "Tool is not registered in Tool Registry.")

    effective_risk_level = risk_level or (
        spec.risk_level
        if spec is not None
        else mcp_definition.risk_tier
        if mcp_definition is not None
        else "medium"
    )
    if duration_ms is None:
        duration_ms = int((time.perf_counter() - started_at) * 1000) if started_at is not None else 0

    audit = create_agent_tool_audit_log(
        db=db,
        requested_by=requested_by,
        tool_name=tool_name,
        action=action,
        risk_level=effective_risk_level,
        status=effective_status,
        input_summary=input_summary,
        output_summary=effective_output,
        task_id=task_id,
        session_id=session_id,
        duration_ms=duration_ms,
        error_message=error_message,
        tenant_id=tenant_id,
        permission_tags=permission_tags,
        commit=commit,
    )
    if record_metric:
        record_tool_call(tool_name, effective_status, effective_risk_level, max(duration_ms, 0) / 1000)
    return audit


def audit_workflow_tool_decision(
    *,
    db: Session,
    requested_by: str,
    task_id: str | None,
    session_id: str | None,
    payload: dict[str, Any],
    record_metric: bool = False,
    tenant_id: str = DEFAULT_TENANT_ID,
    permission_tags: list[str] | None = None,
) -> AgentToolAuditLog:
    tool_name = str(payload.get("tool") or payload.get("tool_name") or "unknown_tool")
    status = str(payload.get("status") or "planned")
    risk_level = str(payload.get("risk_level") or "")
    input_summary = {
        "tool": tool_name,
        "permission_action": payload.get("permission_action"),
        "requires_human_confirm": payload.get("requires_human_confirm"),
        "intent_policy": payload.get("intent_policy") or {},
    }
    output_summary = {
        "status": status,
        "permission_reason": payload.get("permission_reason"),
        "result": payload.get("result"),
    }
    return audit_agent_tool_call(
        db=db,
        requested_by=requested_by,
        tool_name=tool_name,
        action="workflow_decision",
        status=status,
        risk_level=risk_level or None,
        input_summary=input_summary,
        output_summary=output_summary,
        task_id=task_id,
        session_id=session_id,
        duration_ms=int(payload.get("duration_ms") or 0),
        record_metric=record_metric,
        tenant_id=tenant_id,
        permission_tags=permission_tags,
    )
