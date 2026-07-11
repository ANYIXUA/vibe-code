from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from jsonschema import Draft202012Validator
from sqlalchemy.orm import Session

from app.db.models import CodeAgentAuditOutbox, CodeAgentTask, CodeAgentToolCall
from app.services.codeagent_mcp_client import call_codeagent_mcp_tool
from app.services.codeagent_mcp_tools import (
    MCPToolDefinition,
    MCPToolResult,
    get_mcp_tool_definition,
)
from app.services.codeagent_rbac import (
    RbacPolicy,
    evaluate_permission_tags,
    evaluate_role_agent_access,
    load_rbac_policy,
    rbac_policy_version,
    resolve_role_tool_access,
)
from app.services.codeagent_tool_call_store import (
    ToolCallConflict,
    ToolCallCreateRequest,
    ToolCallStateConflict,
    create_or_get_tool_call,
    transition_tool_call,
)
from app.services.opencode_agent_config import get_agent_profile


MCPCall = Callable[[str, dict[str, object]], MCPToolResult]
ConfirmationValidator = Callable[["ToolCallRequest", CodeAgentToolCall], bool]


@dataclass(frozen=True)
class ToolCallContext:
    task_id: str
    session_id: str
    tenant_id: str
    permission_tags: tuple[str, ...]
    requested_by: str
    user_role: str
    agent_name: str


@dataclass(frozen=True)
class ToolCallRequest:
    tool_call_id: str
    context: ToolCallContext
    tool_name: str
    arguments: dict[str, object]
    confirmation_token: str | None = None


@dataclass(frozen=True)
class ToolPolicyDecision:
    tool_call_id: str
    tool_name: str
    valid: bool
    permission_action: str
    requires_human_confirm: bool
    domain: str
    risk_tier: str
    policy_version: str
    reason: str
    error_code: str | None = None


@dataclass(frozen=True)
class ToolObservation:
    tool_call_id: str
    tool_name: str
    status: str
    permission_action: str
    requires_human_confirm: bool
    result: dict[str, object]
    error_code: str | None


def get_tool_risk_tier(tool_name: str) -> str:
    definition = get_mcp_tool_definition(tool_name)
    return definition.risk_tier if definition is not None else "T3"


def _canonical_arguments(arguments: dict[str, object]) -> tuple[dict[str, object], str]:
    encoded = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    normalized = json.loads(encoded)
    return normalized, hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ToolPolicyGateway:
    def __init__(
        self,
        *,
        db: Session,
        mcp_call: MCPCall = call_codeagent_mcp_tool,
        policy: RbacPolicy | None = None,
        confirmation_validator: ConfirmationValidator | None = None,
    ) -> None:
        self.db = db
        self.mcp_call = mcp_call
        self.policy = policy or load_rbac_policy()
        self.policy_version = rbac_policy_version(self.policy)
        self.confirmation_validator = confirmation_validator or (lambda request, ledger: False)

    def decide(self, request: ToolCallRequest) -> ToolPolicyDecision:
        envelope_error = self._validate_envelope(request)
        if envelope_error is not None:
            return self._invalid_decision(request, envelope_error[0], envelope_error[1])

        definition = get_mcp_tool_definition(request.tool_name)
        if definition is None:
            return self._invalid_decision(request, "UNKNOWN_TOOL", "Tool is not registered.")

        argument_error = self._validate_arguments(definition, request.arguments)
        if argument_error is not None:
            return self._invalid_decision(request, "INVALID_TOOL_ARGUMENTS", argument_error)

        if not self._context_matches_task(request.context):
            return self._invalid_decision(
                request,
                "CONTEXT_BOUNDARY_MISMATCH",
                "Tool call context does not match the persisted task boundary.",
            )

        agent_access = evaluate_role_agent_access(
            self.policy,
            request.context.user_role,
            request.context.agent_name,
        )
        if not agent_access.allowed:
            return ToolPolicyDecision(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                valid=True,
                permission_action="deny",
                requires_human_confirm=False,
                domain="admin",
                risk_tier=definition.risk_tier,
                policy_version=self.policy_version,
                reason=agent_access.reason,
            )

        try:
            agent = get_agent_profile(request.context.agent_name)
        except KeyError:
            return self._invalid_decision(request, "UNKNOWN_AGENT", "Agent profile is not registered.")
        access = resolve_role_tool_access(
            self.policy,
            request.context.user_role,
            agent,
            request.tool_name,
        )
        tag_decision = evaluate_permission_tags(
            self.policy,
            access.domain,
            request.context.permission_tags,
        )
        action = access.action if tag_decision.allowed else "deny"
        if definition.risk_tier == "T3" and action == "allow":
            action = "ask"
        reason = f"{access.reason} {tag_decision.reason} Risk tier is {definition.risk_tier}."
        return ToolPolicyDecision(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            valid=True,
            permission_action=action,
            requires_human_confirm=action == "ask",
            domain=access.domain,
            risk_tier=definition.risk_tier,
            policy_version=self.policy_version,
            reason=reason,
        )

    def execute(self, request: ToolCallRequest) -> ToolObservation:
        decision = self.decide(request)
        if not decision.valid:
            status = (
                "invalid_arguments"
                if decision.error_code == "INVALID_TOOL_ARGUMENTS"
                else "permission_denied"
                if decision.error_code == "CONTEXT_BOUNDARY_MISMATCH"
                else "invalid_request"
            )
            return self._observation(request, decision, status=status, error_code=decision.error_code)

        try:
            normalized_arguments, arguments_hash = _canonical_arguments(request.arguments)
        except (TypeError, ValueError):
            return self._observation(
                request,
                decision,
                status="invalid_arguments",
                error_code="INVALID_TOOL_ARGUMENTS",
            )
        create_request = ToolCallCreateRequest(
            tenant_id=request.context.tenant_id,
            task_id=request.context.task_id,
            session_id=request.context.session_id,
            tool_call_id=request.tool_call_id,
            requested_by=request.context.requested_by,
            agent_name=request.context.agent_name,
            tool_name=request.tool_name,
            permission_tags=list(request.context.permission_tags),
            normalized_arguments=normalized_arguments,
            policy_version=decision.policy_version,
            permission_action=decision.permission_action,
        )
        try:
            ledger, created = create_or_get_tool_call(
                self.db,
                create_request,
                arguments_hash,
                commit=False,
            )
        except ToolCallConflict as exc:
            self.db.rollback()
            return self._observation(
                request,
                decision,
                status="conflict",
                error_code="TOOL_CALL_CONFLICT",
                result={"summary": str(exc)},
            )

        if created:
            ledger.permission_action = decision.permission_action
            if decision.permission_action == "deny":
                ledger.status = "denied"
            elif decision.permission_action == "ask":
                ledger.status = "waiting_confirmation"
            self.db.add(self._decision_outbox(request, decision))
            self.db.commit()
            self.db.refresh(ledger)

        terminal_observation = self._terminal_observation(request, decision, ledger)
        if terminal_observation is not None:
            return terminal_observation

        if decision.permission_action == "deny":
            return self._observation(request, decision, status="permission_denied")

        if decision.permission_action == "ask":
            if not request.confirmation_token:
                return self._observation(request, decision, status="waiting_confirmation")
            if not self.confirmation_validator(request, ledger):
                return self._observation(
                    request,
                    decision,
                    status="invalid_confirmation",
                    error_code="INVALID_CONFIRMATION_TOKEN",
                )
            try:
                ledger = transition_tool_call(
                    self.db,
                    tenant_id=request.context.tenant_id,
                    task_id=request.context.task_id,
                    tool_call_id=request.tool_call_id,
                    expected_status="waiting_confirmation",
                    next_status="approved",
                )
            except ToolCallStateConflict:
                return self._state_conflict_observation(request, decision)

        expected_status = "approved" if ledger.status == "approved" else "received"
        try:
            ledger = transition_tool_call(
                self.db,
                tenant_id=request.context.tenant_id,
                task_id=request.context.task_id,
                tool_call_id=request.tool_call_id,
                expected_status=expected_status,
                next_status="executing",
            )
        except ToolCallStateConflict:
            return self._state_conflict_observation(request, decision)

        try:
            mcp_result = self.mcp_call(request.tool_name, normalized_arguments)
        except Exception as exc:
            result = {"status": "failed", "summary": str(exc)}
            final_status = "failed"
            error_code = "MCP_EXECUTION_FAILED"
        else:
            result = dict(mcp_result.result)
            final_status = "succeeded" if mcp_result.status == "success" else "failed"
            error_code = None if final_status == "succeeded" else "MCP_EXECUTION_FAILED"
        ledger = transition_tool_call(
            self.db,
            tenant_id=request.context.tenant_id,
            task_id=request.context.task_id,
            tool_call_id=request.tool_call_id,
            expected_status="executing",
            next_status=final_status,
            result_summary=result,
            error_message=None if final_status == "succeeded" else str(result.get("summary") or "failed"),
        )
        return self._observation(
            request,
            decision,
            status=ledger.status,
            result=dict(ledger.result_summary or {}),
            error_code=error_code,
        )

    def _validate_envelope(self, request: ToolCallRequest) -> tuple[str, str] | None:
        required_values = {
            "tool_call_id": request.tool_call_id,
            "tool_name": request.tool_name,
            "task_id": request.context.task_id,
            "session_id": request.context.session_id,
            "tenant_id": request.context.tenant_id,
            "requested_by": request.context.requested_by,
            "user_role": request.context.user_role,
            "agent_name": request.context.agent_name,
        }
        missing = sorted(name for name, value in required_values.items() if not str(value).strip())
        if missing:
            return "INVALID_TOOL_CALL_ENVELOPE", f"Missing fields: {', '.join(missing)}"
        if len(request.tool_call_id) > 120 or len(request.tool_name) > 100:
            return "INVALID_TOOL_CALL_ENVELOPE", "Tool call envelope exceeds size limits."
        if not isinstance(request.arguments, dict):
            return "INVALID_TOOL_ARGUMENTS", "Tool arguments must be an object."
        return None

    @staticmethod
    def _validate_arguments(
        definition: MCPToolDefinition,
        arguments: dict[str, object],
    ) -> str | None:
        errors = sorted(
            Draft202012Validator(definition.input_schema).iter_errors(arguments),
            key=lambda error: list(error.absolute_path),
        )
        if not errors:
            return None
        error = errors[0]
        path = ".".join(str(part) for part in error.absolute_path) or "arguments"
        return f"{path}: {error.message}"

    def _context_matches_task(self, context: ToolCallContext) -> bool:
        task = self.db.query(CodeAgentTask).filter(CodeAgentTask.id == context.task_id).one_or_none()
        if task is None:
            return False
        return (
            task.tenant_id == context.tenant_id
            and task.session_id == context.session_id
            and task.requested_by == context.requested_by
            and task.agent_name == context.agent_name
            and set(task.permission_tags or []) == set(context.permission_tags)
        )

    def _invalid_decision(
        self,
        request: ToolCallRequest,
        error_code: str,
        reason: str,
    ) -> ToolPolicyDecision:
        return ToolPolicyDecision(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            valid=False,
            permission_action="deny",
            requires_human_confirm=False,
            domain="admin",
            risk_tier=get_tool_risk_tier(request.tool_name),
            policy_version=self.policy_version,
            reason=reason,
            error_code=error_code,
        )

    @staticmethod
    def _decision_outbox(
        request: ToolCallRequest,
        decision: ToolPolicyDecision,
    ) -> CodeAgentAuditOutbox:
        return CodeAgentAuditOutbox(
            tenant_id=request.context.tenant_id,
            permission_tags=list(request.context.permission_tags),
            aggregate_type="tool_call",
            aggregate_id=request.tool_call_id,
            event_type="tool_policy.decided",
            payload={
                "tool_name": request.tool_name,
                "permission_action": decision.permission_action,
                "domain": decision.domain,
                "risk_tier": decision.risk_tier,
                "policy_version": decision.policy_version,
            },
            status="pending",
            attempt_count=0,
            available_at=datetime.now(timezone.utc),
        )

    def _terminal_observation(
        self,
        request: ToolCallRequest,
        decision: ToolPolicyDecision,
        ledger: CodeAgentToolCall,
    ) -> ToolObservation | None:
        if ledger.status == "succeeded":
            return self._observation(
                request,
                decision,
                status="succeeded",
                result=dict(ledger.result_summary or {}),
            )
        if ledger.status == "failed":
            return self._observation(
                request,
                decision,
                status="failed",
                result=dict(ledger.result_summary or {}),
                error_code="MCP_EXECUTION_FAILED",
            )
        if ledger.status == "denied":
            return self._observation(request, decision, status="permission_denied")
        if ledger.status == "executing":
            return self._observation(
                request,
                decision,
                status="in_progress",
                error_code="TOOL_CALL_IN_PROGRESS",
            )
        if ledger.status == "waiting_confirmation" and not request.confirmation_token:
            return self._observation(request, decision, status="waiting_confirmation")
        return None

    def _state_conflict_observation(
        self,
        request: ToolCallRequest,
        decision: ToolPolicyDecision,
    ) -> ToolObservation:
        self.db.rollback()
        return self._observation(
            request,
            decision,
            status="conflict",
            error_code="TOOL_CALL_STATE_CONFLICT",
        )

    @staticmethod
    def _observation(
        request: ToolCallRequest,
        decision: ToolPolicyDecision,
        *,
        status: str,
        result: dict[str, object] | None = None,
        error_code: str | None = None,
    ) -> ToolObservation:
        return ToolObservation(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            status=status,
            permission_action=decision.permission_action,
            requires_human_confirm=decision.requires_human_confirm,
            result=dict(result or {}),
            error_code=error_code,
        )
