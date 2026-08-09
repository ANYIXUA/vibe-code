from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from jsonschema import Draft202012Validator
from sqlalchemy.orm import Session

from app.core.runtime import get_runtime
from app.core.observability import record_mcp_result_truncation
from app.db.models import CodeAgentAuditOutbox, CodeAgentTask, CodeAgentToolCall
from app.services.codeagent_mcp_client import call_codeagent_mcp_tool
from app.services.codeagent_mcp_tools import (
    CODEAGENT_EXECUTION_CONTEXT_KEY,
    MCPToolDefinition,
    MCPToolResult,
    SANDBOX_TOOL_NAMES,
    bound_mcp_result_payload,
    get_mcp_tool_definition,
    redact_sensitive_data,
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
from app.services.policy_availability import PolicyUnavailableError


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
    reason: str = ""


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
        self._dynamic_policy = policy is None
        self.policy_unavailable: PolicyUnavailableError | None = None
        if policy is not None:
            self.policy = policy
        else:
            try:
                self.policy = load_rbac_policy()
            except PolicyUnavailableError as exc:
                self.policy = None
                self.policy_unavailable = exc
        self.policy_version = (
            rbac_policy_version(self.policy) if self.policy is not None else "unavailable"
        )
        self.confirmation_validator = confirmation_validator or (lambda request, ledger: False)
        self._validators: dict[str, Draft202012Validator] = {}
        self._task_context_cache: dict[str, tuple[object, ...] | None] = {}
        self._decision_cache: dict[tuple[object, ...], ToolPolicyDecision] = {}
        self._agent_policy_versions: dict[str, str] = {}

    def decide(self, request: ToolCallRequest) -> ToolPolicyDecision:
        envelope_error = self._validate_envelope(request)
        if envelope_error is not None:
            return self._invalid_decision(request, envelope_error[0], envelope_error[1])

        self._refresh_dynamic_policy()
        if self.policy is None:
            return self._invalid_decision(
                request,
                "POLICY_UNAVAILABLE",
                "Required tool authorization policy is unavailable.",
            )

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
            decision = ToolPolicyDecision(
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
            return decision

        try:
            agent = get_agent_profile(request.context.agent_name)
        except KeyError:
            return self._invalid_decision(request, "UNKNOWN_AGENT", "Agent profile is not registered.")
        except PolicyUnavailableError:
            return self._invalid_decision(
                request,
                "POLICY_UNAVAILABLE",
                "Required agent authorization policy is unavailable.",
            )
        agent_policy_version = hashlib.sha256(
            json.dumps(
                {
                    "name": agent.name,
                    "tools": dict(sorted(agent.tools.items())),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        previous_agent_version = self._agent_policy_versions.get(agent.name)
        if previous_agent_version is not None and previous_agent_version != agent_policy_version:
            self._decision_cache.clear()
        self._agent_policy_versions[agent.name] = agent_policy_version

        decision_key = self._decision_cache_key(request)
        cached = self._decision_cache.get(decision_key)
        if cached is not None:
            return cached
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
        decision = ToolPolicyDecision(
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
        self._decision_cache[decision_key] = decision
        return decision

    def _refresh_dynamic_policy(self) -> None:
        if not self._dynamic_policy:
            return
        try:
            policy = load_rbac_policy()
        except PolicyUnavailableError as exc:
            self.policy = None
            self.policy_unavailable = exc
            if self.policy_version != "unavailable":
                self._decision_cache.clear()
            self.policy_version = "unavailable"
            return
        policy_version = rbac_policy_version(policy)
        if policy_version != self.policy_version:
            self._decision_cache.clear()
        self.policy = policy
        self.policy_unavailable = None
        self.policy_version = policy_version

    def execute(self, request: ToolCallRequest) -> ToolObservation:
        started_at = time.perf_counter()
        decision = self.decide(request)
        if not decision.valid:
            status = (
                "invalid_arguments"
                if decision.error_code == "INVALID_TOOL_ARGUMENTS"
                else "permission_denied"
                if decision.error_code in {"CONTEXT_BOUNDARY_MISMATCH", "POLICY_UNAVAILABLE"}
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
            if decision.permission_action == "deny":
                ledger = transition_tool_call(
                    self.db,
                    tenant_id=request.context.tenant_id,
                    task_id=request.context.task_id,
                    tool_call_id=request.tool_call_id,
                    expected_status="received",
                    next_status="denied",
                    commit=False,
                )
            elif decision.permission_action == "ask":
                ledger = transition_tool_call(
                    self.db,
                    tenant_id=request.context.tenant_id,
                    task_id=request.context.task_id,
                    tool_call_id=request.tool_call_id,
                    expected_status="received",
                    next_status="waiting_confirmation",
                    commit=False,
                )
            self.db.add(self._decision_outbox(request, decision, ledger))
            self.db.commit()
            self.db.refresh(ledger)

        terminal_observation = self._terminal_observation(request, decision, ledger)
        if terminal_observation is not None:
            return terminal_observation

        if decision.permission_action == "deny":
            return self._observation(request, decision, status="permission_denied")

        if decision.permission_action == "ask" and ledger.status == "waiting_confirmation":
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

        was_human_approved = ledger.status == "approved" and decision.permission_action == "ask"
        expected_status = "approved" if ledger.status == "approved" else "received"
        execution_claim_id = str(uuid.uuid4())
        try:
            ledger = transition_tool_call(
                self.db,
                tenant_id=request.context.tenant_id,
                task_id=request.context.task_id,
                tool_call_id=request.tool_call_id,
                expected_status=expected_status,
                next_status="executing",
                execution_claim_id=execution_claim_id,
            )
        except ToolCallStateConflict:
            return self._state_conflict_observation(request, decision)

        execution_arguments = dict(normalized_arguments)
        if request.tool_name == "readonly_sql_query" and was_human_approved:
            execution_arguments["human_confirmed"] = True
        if request.tool_name in SANDBOX_TOOL_NAMES:
            execution_arguments[CODEAGENT_EXECUTION_CONTEXT_KEY] = (
                self._sandbox_execution_context(request.context)
            )
        try:
            mcp_result = self.mcp_call(request.tool_name, execution_arguments)
        except Exception as exc:
            raw_result = {"status": "failed", "summary": str(exc)}
            final_status = "failed"
            observation_status = "failed"
            error_code = "MCP_EXECUTION_FAILED"
        else:
            raw_result = dict(mcp_result.result)
            final_status = "succeeded" if mcp_result.status == "success" else "failed"
            mcp_error_code = str(raw_result.get("error_code") or "").strip()
            if final_status == "succeeded":
                observation_status = "succeeded"
                error_code = None
            elif mcp_error_code == "MCP_INVALID_ARGUMENTS":
                observation_status = "invalid_arguments"
                error_code = mcp_error_code
            else:
                observation_status = "failed"
                error_code = "MCP_EXECUTION_FAILED"
        definition = get_mcp_tool_definition(request.tool_name)
        configured_limit = get_runtime().settings.codeagent_mcp_max_result_bytes
        tool_limit = definition.max_result_bytes if definition is not None else configured_limit
        max_result_bytes = min(tool_limit, configured_limit)
        result = bound_mcp_result_payload(raw_result, max_bytes=max_result_bytes)
        if result.get("result_truncated") is True and raw_result.get("result_truncated") is not True:
            record_mcp_result_truncation(request.tool_name)
        ledger = transition_tool_call(
            self.db,
            tenant_id=request.context.tenant_id,
            task_id=request.context.task_id,
            tool_call_id=request.tool_call_id,
            expected_status="executing",
            expected_claim_id=execution_claim_id,
            next_status=final_status,
            result_summary=result,
            error_message=None if final_status == "succeeded" else str(result.get("summary") or "failed"),
            execution_claim_id=execution_claim_id,
            commit=False,
        )
        duration_ms = int((time.perf_counter() - started_at) * 1000)
        audit_arguments = dict(execution_arguments)
        audit_arguments.pop(CODEAGENT_EXECUTION_CONTEXT_KEY, None)
        self.db.add(
            self._execution_outbox(
                request,
                decision,
                ledger,
                normalized_arguments=audit_arguments,
                result=result,
                duration_ms=duration_ms,
                error_code=error_code,
            )
        )
        self.db.commit()
        self.db.refresh(ledger)
        return self._observation(
            request,
            decision,
            status=observation_status,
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

    def _validate_arguments(
        self,
        definition: MCPToolDefinition,
        arguments: dict[str, object],
    ) -> str | None:
        validator = self._validators.get(definition.name)
        if validator is None:
            validator = Draft202012Validator(definition.input_schema)
            self._validators[definition.name] = validator
        errors = sorted(
            validator.iter_errors(arguments),
            key=lambda error: list(error.absolute_path),
        )
        if not errors:
            return None
        error = errors[0]
        path = ".".join(str(part) for part in error.absolute_path) or "arguments"
        return f"{path}: {error.message}"

    def _context_matches_task(self, context: ToolCallContext) -> bool:
        persisted = self._task_context_cache.get(context.task_id)
        if context.task_id not in self._task_context_cache:
            task = self.db.query(CodeAgentTask).filter(CodeAgentTask.id == context.task_id).one_or_none()
            persisted = (
                task.tenant_id,
                task.session_id,
                task.requested_by,
                task.agent_name,
                frozenset(task.permission_tags or []),
                task.parent_task_id,
                task.sandbox_binding_id,
            ) if task is not None else None
            self._task_context_cache[context.task_id] = persisted
        if persisted is None:
            return False
        return persisted[:5] == (
            context.tenant_id,
            context.session_id,
            context.requested_by,
            context.agent_name,
            frozenset(context.permission_tags),
        )

    def _sandbox_execution_context(self, context: ToolCallContext) -> dict[str, object]:
        persisted = self._task_context_cache.get(context.task_id)
        if persisted is None:
            raise RuntimeError("Persisted sandbox task context is unavailable.")
        return {
            "task_id": context.task_id,
            "parent_task_id": persisted[5],
            "sandbox_binding_id": persisted[6],
            "tenant_id": persisted[0],
        }

    @staticmethod
    def _decision_cache_key(request: ToolCallRequest) -> tuple[object, ...]:
        encoded_arguments = json.dumps(
            request.arguments,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return (
            request.tool_call_id,
            request.context.task_id,
            request.context.session_id,
            request.context.tenant_id,
            request.context.requested_by,
            request.context.user_role,
            request.context.agent_name,
            frozenset(request.context.permission_tags),
            request.tool_name,
            encoded_arguments,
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
        ledger: CodeAgentToolCall,
    ) -> CodeAgentAuditOutbox:
        safe_arguments = redact_sensitive_data(request.arguments)
        assert isinstance(safe_arguments, dict)
        return CodeAgentAuditOutbox(
            tenant_id=request.context.tenant_id,
            permission_tags=list(request.context.permission_tags),
            aggregate_type="tool_call",
            aggregate_id=ledger.id,
            event_type="tool_policy.decided",
            payload={
                "tool_name": request.tool_name,
                "requested_by": request.context.requested_by,
                "task_id": request.context.task_id,
                "session_id": request.context.session_id,
                "action": "policy_decision",
                "risk_level": decision.risk_tier,
                "status": decision.permission_action,
                "permission_action": decision.permission_action,
                "domain": decision.domain,
                "risk_tier": decision.risk_tier,
                "policy_version": decision.policy_version,
                "input_summary": {
                    "tool_call_id": request.tool_call_id,
                    "arguments": safe_arguments,
                },
                "output_summary": {
                    "permission_action": decision.permission_action,
                    "requires_human_confirm": decision.requires_human_confirm,
                    "reason": decision.reason,
                },
            },
            status="pending",
            attempt_count=0,
            available_at=datetime.now(timezone.utc),
        )

    @staticmethod
    def _execution_outbox(
        request: ToolCallRequest,
        decision: ToolPolicyDecision,
        ledger: CodeAgentToolCall,
        *,
        normalized_arguments: dict[str, object],
        result: dict[str, object],
        duration_ms: int,
        error_code: str | None,
    ) -> CodeAgentAuditOutbox:
        safe_arguments = redact_sensitive_data(normalized_arguments)
        safe_result = redact_sensitive_data(result)
        assert isinstance(safe_arguments, dict)
        assert isinstance(safe_result, dict)
        return CodeAgentAuditOutbox(
            tenant_id=request.context.tenant_id,
            permission_tags=list(request.context.permission_tags),
            aggregate_type="tool_call",
            aggregate_id=ledger.id,
            event_type="tool_execution.completed",
            payload={
                "tool_name": request.tool_name,
                "requested_by": request.context.requested_by,
                "task_id": request.context.task_id,
                "session_id": request.context.session_id,
                "action": "execute",
                "risk_level": decision.risk_tier,
                "status": ledger.status,
                "duration_ms": duration_ms,
                "error_message": str(result.get("summary") or "") if error_code else None,
                "input_summary": {
                    "tool_call_id": request.tool_call_id,
                    "arguments": safe_arguments,
                },
                "output_summary": {
                    "result": safe_result,
                    "error_code": error_code,
                },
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
            result = dict(ledger.result_summary or {})
            stored_error_code = str(result.get("error_code") or "").strip()
            return self._observation(
                request,
                decision,
                status=(
                    "invalid_arguments"
                    if stored_error_code == "MCP_INVALID_ARGUMENTS"
                    else "failed"
                ),
                result=result,
                error_code=(
                    stored_error_code
                    if stored_error_code == "MCP_INVALID_ARGUMENTS"
                    else "MCP_EXECUTION_FAILED"
                ),
            )
        if ledger.status == "denied":
            return self._observation(request, decision, status="permission_denied")
        if ledger.status == "canceled":
            return self._observation(
                request,
                decision,
                status="permission_denied",
                result=dict(ledger.result_summary or {"summary": "Human rejected this tool call."}),
                error_code="HUMAN_REJECTED_TOOL_CALL",
                requires_human_confirm=False,
            )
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
        requires_human_confirm: bool | None = None,
    ) -> ToolObservation:
        return ToolObservation(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            status=status,
            permission_action=decision.permission_action,
            requires_human_confirm=(
                decision.requires_human_confirm
                if requires_human_confirm is None
                else requires_human_confirm
            ),
            result=dict(result or {}),
            error_code=error_code,
            reason=decision.reason,
        )
