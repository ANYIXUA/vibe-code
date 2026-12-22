from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace, field
from datetime import datetime, timezone

from jsonschema import Draft202012Validator
from sqlalchemy.orm import Session

from app.core.runtime import RuntimeContextNotBound, get_runtime
from app.core.observability import record_mcp_result_truncation
from app.db.models import CodeAgentAttachmentTask, CodeAgentAuditOutbox, CodeAgentTask, CodeAgentToolCall, CodeAgentSideEffectReceipt
from app.services.codeagent_execution_store import task_lease_expired
from app.services.codeagent_sandbox_paths import sandbox_virtual_path
from app.services.codeagent_workspace import WorkspaceViolation
from app.services.codeagent_mcp_client import call_codeagent_mcp_tool
from app.services.model_governance import model_call_context
from app.services.codeagent_side_effects import (
    SideEffectKeyConflict, claim_side_effect, default_side_effect_adapters,
    finish_side_effect, pause_for_manual_review, invoke_side_effect,
)
from app.services.codeagent_mcp_tools import (
    CODEAGENT_EXECUTION_CONTEXT_KEY,
    ATTACHMENT_TOOLS,
    GET_TOOL_RESULT,
    MCPToolDefinition,
    MCPToolResult,
    SANDBOX_TOOL_NAMES,
    SENSITIVE_TOOLS,
    archive_tool_result,
    bound_mcp_result_payload,
    get_mcp_tool_definition,
    redact_sensitive_data,
    safe_tool_observation,
    validate_tool_result_archive,
)
from app.services.codeagent_budget_ledger import (
    BudgetCheck,
    BudgetConcurrencyError,
    evaluate_and_consume_budget,
    load_budget_policy,
)
from app.services.codeagent_context_trust import (
    ContextTrustState,
    evaluate_context_trust,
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
from app.services.codeagent_trusted_data import (
    TrustedDataDecision,
    classify_tool_result,
    load_trusted_data_policy,
)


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
    execution_claim_id: str | None = None


@dataclass(frozen=True)
class ToolCallRequest:
    tool_call_id: str
    context: ToolCallContext
    tool_name: str
    arguments: dict[str, object]
    confirmation_token: str | None = None
    on_intent: Callable | None = field(default=None, compare=False, repr=False)
    on_observation: Callable | None = field(default=None, compare=False, repr=False)
    user_constraints: tuple[dict, ...] = field(default=(), repr=False)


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
    context_is_trusted: bool = True
    context_boundary_tool_call_id: str | None = None
    context_boundary_tool_name: str | None = None
    decision_escalated: bool = False
    constraint_ids: tuple[str, ...] = ()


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
    trust: str | None = None
    context_is_trusted: bool = True
    context_sensitive_origin: dict[str, str] | None = None
    decision_escalated: bool = False
    budget: dict[str, object] | None = None
    budget_approved: bool = False


# 从 MCP 定义读取风险级别，未知工具按最高风险 T3 处理。
def get_tool_risk_tier(tool_name: str) -> str:
    definition = get_mcp_tool_definition(tool_name)
    return definition.risk_tier if definition is not None else "T3"


# 日志、工单和只读 SQL 当前均缺少可由网关验证的结构化起止时间。
_UNBOUNDED_DATA_TOOLS = {"log_query", "ticket_query", "fetch_latest_logs", "readonly_sql_query"}
# 本地和开发沙箱运行的项目命令没有确定的网络隔离保证。
_NETWORK_TOOLS = _UNBOUNDED_DATA_TOOLS | {"web_search_engine", "deepresearch_retrieval", "run_test", "run_build"}


def tool_constraint_violations(request: ToolCallRequest, *, side_effect: bool, local: bool = False) -> tuple[str, ...]:
    name = request.tool_name
    blocked = []
    for entry in request.user_constraints:
        if entry["status"] != "active" or entry["hardness"] != "hard":
            continue
        predicate, value = entry["predicate"], entry["value"]
        if predicate in {"only_modify", "no_migrations"} and name == "apply_patch":
            try:
                path = sandbox_virtual_path(request.arguments["file_path"])
                if predicate == "only_modify":
                    violates = path not in {sandbox_virtual_path(p) for p in value}
                else:
                    violates = any(part.casefold() in {"migration", "migrations", "alembic"}
                                   for part in path.parts)
            except WorkspaceViolation:
                violates = True
        else:
            violates = (
                (predicate == "forbid_tool" and name == value)
                or (predicate == "read_only" and side_effect)
                or (predicate == "time_window" and name in _UNBOUNDED_DATA_TOOLS)
                or (predicate == "no_network" and name in _NETWORK_TOOLS)
                # 服务端写入走 T3 审批，本地补丁没有可消费的审批令牌。
                or (predicate == "ask_before_write" and local and name == "apply_patch")
            )
        if violates:
            blocked.append(entry["constraint_id"])
    return tuple(blocked)


# 规范 JSON 参数并计算稳定哈希，作为调用幂等与业务键冲突校验依据。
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
    # 绑定数据库、执行器和副作用适配器，并初始化授权策略及决策缓存。
    def __init__(
        self,
        *,
        db: Session,
        mcp_call: MCPCall = call_codeagent_mcp_tool,
        policy: RbacPolicy | None = None,
        side_effect_adapters: dict | None = None,
        confirmation_validator: ConfirmationValidator | None = None,
    ) -> None:
        self.db = db
        self.side_effect_adapters = default_side_effect_adapters(db)
        if side_effect_adapters:
            self.side_effect_adapters.update(side_effect_adapters)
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
        decision = self._policy_decision(request)
        if not decision.valid or decision.permission_action == "deny" or not request.user_constraints:
            return decision
        # 缓存只复用基础策略，每次执行和审批恢复都核对本次有效约束。
        blocked = tool_constraint_violations(request, side_effect=request.tool_name in self.side_effect_adapters)
        if blocked:
            return replace(decision, permission_action="deny", requires_human_confirm=False,
                           error_code="USER_CONSTRAINT_BLOCKED", reason="Blocked by active user constraints.",
                           constraint_ids=blocked)
        return decision

    # 依次验证请求、任务边界、角色权限、标签及可信上下文，生成收紧后的工具决策。
    def _policy_decision(self, request: ToolCallRequest) -> ToolPolicyDecision:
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

        attachment_task = self._task_context_cache[request.context.task_id][7]
        from app.services.codeagent_repository_execution import SERVICE_REPOSITORY_TOOLS
        repository_task = self.db.get(CodeAgentTask, request.context.task_id, populate_existing=True)
        if repository_task.repository_reading and request.tool_name in SERVICE_REPOSITORY_TOOLS:
            return self._invalid_decision(request, "REPOSITORY_TOOL_SCOPE",
                                          "Use the bound repository reading tools for this task.")
        attachment_binding = self.db.get(CodeAgentAttachmentTask, request.context.task_id, populate_existing=True) if attachment_task else None
        unified = bool(attachment_binding and (attachment_binding.state or {}).get("unified_agent"))
        if ((not attachment_task and request.tool_name in ATTACHMENT_TOOLS)
                or (attachment_task and not unified and request.tool_name not in ATTACHMENT_TOOLS
                    and request.tool_name != "deepresearch_retrieval")):
            return ToolPolicyDecision(request.tool_call_id, request.tool_name, True, "deny", False,
                "workspace_read", definition.risk_tier, self.policy_version,
                "Tool is outside the current task's attachment scope.", "ATTACHMENT_TOOL_SCOPE")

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
        # 角色和 Agent 权限只会合并收紧，随后还必须通过权限域标签校验。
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
        static_action = access.action if tag_decision.allowed else "deny"

        try:
            settings = get_runtime().settings
            trust_enabled = settings.codeagent_context_trust_enabled
            budgets_enabled = settings.codeagent_budgets_enabled
        except RuntimeContextNotBound:
            trust_enabled = False
            budgets_enabled = False
        context_trust = ContextTrustState(
            context_is_trusted=True,
            boundary_tool_call_id=None,
            boundary_tool_name=None,
            ledger_updated_at=None,
        )
        trust_policy_version = "off"
        budget_policy_version = "off"
        try:
            if trust_enabled:
                trust_policy = load_trusted_data_policy()
                trust_policy_version = trust_policy.version
                context_trust = evaluate_context_trust(self.db, request.context.task_id)
            if budgets_enabled:
                budget_policy = load_budget_policy()
                budget_policy_version = budget_policy.version
        except PolicyUnavailableError:
            return self._invalid_decision(
                request,
                "POLICY_UNAVAILABLE",
                "Required context trust or budget policy is unavailable.",
            )

        effective_policy_version = self._effective_policy_version(
            trust_policy_version,
            budget_policy_version,
        )
        decision_key = self._decision_cache_key(
            request,
            effective_policy_version=effective_policy_version,
            context_trust=context_trust,
        )
        cached = self._decision_cache.get(decision_key)
        if cached is not None:
            return cached

        action = static_action
        decision_escalated = False
        reason_parts = [
            access.reason,
            tag_decision.reason,
            f"Risk tier is {definition.risk_tier}.",
        ]
        if (
            static_action == "allow"
            and request.tool_name in SENSITIVE_TOOLS
            and not context_trust.context_is_trusted
        ):
            action = "ask" if definition.risk_tier == "T1" else "deny"
            decision_escalated = True
            reason_parts.append(
                "Context contains an untrusted result from "
                f"{context_trust.boundary_tool_name}"
                f"({context_trust.boundary_tool_call_id}); static allow escalated to {action}."
            )
        if definition.risk_tier == "T3" and action == "allow":
            action = "ask"
        reason = " ".join(reason_parts)
        decision = ToolPolicyDecision(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            valid=True,
            permission_action=action,
            requires_human_confirm=action == "ask",
            domain=access.domain,
            risk_tier=definition.risk_tier,
            policy_version=effective_policy_version,
            reason=reason,
            context_is_trusted=context_trust.context_is_trusted,
            context_boundary_tool_call_id=context_trust.boundary_tool_call_id,
            context_boundary_tool_name=context_trust.boundary_tool_name,
            decision_escalated=decision_escalated,
        )
        self._decision_cache[decision_key] = decision
        return decision

    # 重载动态 RBAC，版本变化或策略不可用时清空旧决策缓存。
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

    # 包装执行与观察回调的事务收尾，异常时回滚尚未提交的状态。
    def execute(self, request: ToolCallRequest) -> ToolObservation:
        callback = request.on_observation
        notified = False
        # 转发观察并标记已通知，避免同一次执行重复调用观察回调。
        def notify(observation):
            nonlocal notified
            callback(observation)
            notified = True
        staged = replace(request, on_observation=notify) if callback else request
        try:
            observation = self._execute(staged)
            if callback and not notified and observation.error_code != "EXECUTION_CLAIM_LOST":
                callback(observation)
                self.db.commit()
            return observation
        except Exception:
            self.db.rollback()
            raise

    # 在调用方提供回调时暂存观察，便于与工具状态在同一事务保存。
    @staticmethod
    def _notify_observation(request, observation):
        if request.on_observation is not None:
            request.on_observation(observation)

    # 统一编排授权、确认、预算预留、执行认领和结果落库，未知副作用转入对账。
    def _execute(self, request: ToolCallRequest) -> ToolObservation:
        started_at = time.perf_counter()
        decision = self.decide(request)
        task = self.db.get(CodeAgentTask, request.context.task_id, populate_existing=True)
        if (decision.valid and task is not None and task.repository_reading
                and decision.permission_action == "deny" and not decision.constraint_ids):
            return self._observation(request, decision, status="permission_denied",
                                     error_code=decision.error_code or "REPOSITORY_PERMISSION_DENIED")
        if decision.valid and decision.permission_action != "deny":
            task = self.db.get(CodeAgentTask, request.context.task_id, populate_existing=True)
            if task.repository_reading:
                from app.services.codeagent_repository_execution import authorized_binding
                from app.services.codeagent_repository_snapshot import RepositorySnapshotError
                try:
                    authorized_binding(self.db, task)
                except RepositorySnapshotError as exc:
                    return self._observation(request, decision, status="permission_denied",
                                             error_code=exc.code, result={"summary": str(exc)})
        if not decision.valid:
            status = (
                "invalid_arguments"
                if decision.error_code == "INVALID_TOOL_ARGUMENTS"
                else "permission_denied"
                if decision.error_code in {"CONTEXT_BOUNDARY_MISMATCH", "POLICY_UNAVAILABLE", "REPOSITORY_TOOL_SCOPE"}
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
            self.db.query(CodeAgentTask).filter_by(id=request.context.task_id,
                tenant_id=request.context.tenant_id).with_for_update().one()
            ledger, created = create_or_get_tool_call(
                self.db,
                create_request,
                arguments_hash,
                commit=False,
            )
        except ToolCallConflict as exc:
            self.db.rollback()
            if decision.constraint_ids:
                # 旧审批或预算许可不能覆盖恢复时从用户原文重建的约束。
                return self._observation(request, decision, status="permission_denied",
                    error_code=decision.error_code, result={"constraint_ids": list(decision.constraint_ids)})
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
                    result_summary={"constraint_ids": list(decision.constraint_ids)} if decision.constraint_ids else {},
                    observation_error_code=decision.error_code if decision.constraint_ids else None,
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
            if decision.permission_action in {"deny", "ask"}:
                observation = self._terminal_observation(request, decision, ledger)
                self._notify_observation(request, observation)
                self.db.commit()
                self.db.refresh(ledger)
                return observation

        stored_summary = dict(ledger.result_summary or {})
        stored_budget_gate = stored_summary.get("budget_gate")
        if isinstance(stored_budget_gate, dict) and not decision.constraint_ids:
            stored_action = str(stored_budget_gate.get("action") or "")
            if stored_action in {"require_approval", "deny"}:
                decision = replace(
                    decision,
                    permission_action=("ask" if stored_action == "require_approval" else "deny"),
                    requires_human_confirm=stored_action == "require_approval",
                    reason=str(stored_summary.get("summary") or decision.reason),
                    decision_escalated=True,
                )

        adapter = self.side_effect_adapters.get(request.tool_name)
        previous_tool_claim = ledger.execution_claim_id
        replacing_worker = (request.context.execution_claim_id is not None
                            and request.context.execution_claim_id != ledger.task_execution_claim_id)
        recovering_read = ledger.status == "executing" and adapter is None and replacing_worker
        if ledger.status in {"executing", "outcome_unknown"} and adapter is not None and (
                replacing_worker or ledger.status == "outcome_unknown"):
            active_task = self.db.query(CodeAgentTask).filter_by(id=request.context.task_id,
                tenant_id=request.context.tenant_id).populate_existing().with_for_update().one()
            if active_task.execution_claim_id != request.context.execution_claim_id:
                self.db.rollback()
                return self._observation(request, decision, status="conflict", error_code="EXECUTION_CLAIM_LOST")
            receipt = self.db.query(CodeAgentSideEffectReceipt).filter_by(tenant_id=ledger.tenant_id,
                tool_name=ledger.tool_name, operation_key=ledger.side_effect_key).with_for_update().one_or_none()
            if ledger.status == "executing":
                ledger = transition_tool_call(self.db, tenant_id=ledger.tenant_id, task_id=ledger.task_id,
                    tool_call_id=ledger.tool_call_id, expected_status="executing", expected_claim_id=previous_tool_claim,
                    next_status="outcome_unknown", result_summary={"summary": "Interrupted provider outcome requires lookup"},
                    commit=False, max_attempts=1)
                if receipt is not None and receipt.source_tool_call_id == ledger.id:
                    finish_side_effect(self.db, receipt, ledger, status="outcome_unknown", result=dict(ledger.result_summary))
            observation = self._terminal_observation(request, decision, ledger)
            self._notify_observation(request, observation)
            pause_for_manual_review(self.db, ledger, emit_event=request.on_observation is None,
                                    expected_task_claim_id=request.context.execution_claim_id)
            self.db.commit()
            return observation
        terminal_observation = None if recovering_read else self._terminal_observation(request, decision, ledger)
        if (task is not None and task.repository_reading and terminal_observation is not None
                and decision.permission_action == "ask" and ledger.permission_action != "ask"):
            return self._observation(request, decision, status="permission_denied",
                                     error_code="REPOSITORY_REAUTHORIZATION_REQUIRED")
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
                    commit=False,
                )
            except ToolCallStateConflict:
                return self._state_conflict_observation(request, decision)

        expected_status = "executing" if recovering_read else "approved" if ledger.status == "approved" else "received"
        try:
            settings = get_runtime().settings
            trust_enabled = settings.codeagent_context_trust_enabled
            budgets_enabled = settings.codeagent_budgets_enabled
        except RuntimeContextNotBound:
            trust_enabled = False
            budgets_enabled = False

        trust_decision: TrustedDataDecision | None = None
        if trust_enabled:
            try:
                trust_decision = classify_tool_result(
                    request.tool_name,
                    normalized_arguments,
                    {},
                )
            except PolicyUnavailableError:
                return self._deny_before_execution(
                    request,
                    decision,
                    ledger,
                    expected_status=expected_status,
                    error_code="POLICY_UNAVAILABLE",
                    reason="Required trusted-data policy became unavailable before execution.",
                )

        budget_check: BudgetCheck | None = None
        budget_approved = False
        if budgets_enabled:
            approved_overage = (
                ledger.status == "approved"
                and isinstance(stored_budget_gate, dict)
                and stored_budget_gate.get("action") == "require_approval"
            )
            approved_bucket_names = frozenset(
                str(item.get("bucket_name") or "")
                for item in (
                    stored_budget_gate.get("exceeded", [])
                    if isinstance(stored_budget_gate, dict)
                    else []
                )
                if isinstance(item, dict) and item.get("bucket_name")
            )
            try:
                # 在外层执行意图事务内预留预算，使重放不会重复扣减同一工具调用。
                budget_check = evaluate_and_consume_budget(
                    self.db,
                    tenant_id=request.context.tenant_id,
                    task_id=request.context.task_id,
                    tool_call=ledger,
                    tool_name=request.tool_name,
                    approved_overage=approved_overage,
                    approved_bucket_names=(
                        approved_bucket_names if approved_overage else None
                    ),
                )
            except PolicyUnavailableError:
                return self._deny_before_execution(
                    request,
                    decision,
                    ledger,
                    expected_status=expected_status,
                    error_code="POLICY_UNAVAILABLE",
                    reason="Required budget policy became unavailable before execution.",
                )
            except BudgetConcurrencyError:
                self.db.rollback()
                denied_decision = replace(
                    decision,
                    permission_action="deny",
                    requires_human_confirm=False,
                    reason="Task budget could not be reserved safely before execution.",
                    error_code="BUDGET_CONCURRENCY_DENIED",
                    decision_escalated=True,
                )
                return self._observation(
                    request,
                    denied_decision,
                    status="permission_denied",
                    error_code="BUDGET_CONCURRENCY_DENIED",
                )
            if not budget_check.allowed:
                public_budget = self._budget_payload(budget_check)
                budget_action = (
                    "require_approval" if budget_check.requires_approval else "deny"
                )
                reason = self._budget_reason(budget_check)
                decision = replace(
                    decision,
                    permission_action=("ask" if budget_check.requires_approval else "deny"),
                    requires_human_confirm=budget_check.requires_approval,
                    reason=reason,
                    decision_escalated=True,
                )
                next_status = (
                    "waiting_confirmation" if budget_check.requires_approval else "denied"
                )
                result_summary = {
                    "status": (
                        "budget_approval_required"
                        if budget_check.requires_approval
                        else "budget_denied"
                    ),
                    "summary": reason,
                    "budget_gate": {
                        "action": budget_action,
                        **public_budget,
                    },
                }
                try:
                    ledger = transition_tool_call(
                        self.db,
                        tenant_id=request.context.tenant_id,
                        task_id=request.context.task_id,
                        tool_call_id=request.tool_call_id,
                        expected_status=expected_status,
                        **({"expected_claim_id": previous_tool_claim} if recovering_read else {}),
                        next_status=next_status,
                        result_summary=result_summary,
                        commit=False,
                    )
                except ToolCallStateConflict:
                    return self._state_conflict_observation(request, decision)
                observation = self._observation(
                    request,
                    decision,
                    status=(
                        "waiting_confirmation"
                        if budget_check.requires_approval
                        else "permission_denied"
                    ),
                    result=dict(ledger.result_summary or {}),
                    error_code=(
                        "BUDGET_APPROVAL_REQUIRED"
                        if budget_check.requires_approval
                        else "BUDGET_EXCEEDED"
                    ),
                    budget=public_budget,
                )
                self._notify_observation(request, observation)
                self.db.commit()
                return observation
            budget_approved = approved_overage and bool(budget_check.exceeded)

        was_human_approved = (ledger.status == "approved" or recovering_read) and decision.permission_action == "ask"
        active_task = self.db.query(CodeAgentTask).filter_by(id=request.context.task_id,
            tenant_id=request.context.tenant_id).populate_existing().with_for_update().one_or_none()
        if (active_task is None or active_task.is_deleted
                or active_task.cancel_requested_at is not None
                or task_lease_expired(active_task)
                or active_task.execution_claim_id != request.context.execution_claim_id
                or active_task.status not in {"queued", "running"}):
            self.db.rollback()
            return self._observation(request, decision, status="conflict", error_code="EXECUTION_CLAIM_LOST")
        effect_receipt, effect_owned = None, False
        if adapter is not None:
            try:
                # 服务端业务键决定发送权；已有未知回执必须查询对账，不能再次发送。
                effect_receipt, effect_owned = claim_side_effect(self.db, request, ledger, adapter)
            except SideEffectKeyConflict:
                ledger = transition_tool_call(self.db, tenant_id=ledger.tenant_id, task_id=ledger.task_id,
                    tool_call_id=ledger.tool_call_id, expected_status=expected_status, next_status="failed",
                    result_summary={"error_code": "SIDE_EFFECT_KEY_CONFLICT"}, commit=False, max_attempts=1)
                self.db.add(self._execution_outbox(request, decision, ledger,
                    normalized_arguments=normalized_arguments, result=dict(ledger.result_summary),
                    duration_ms=0, error_code="SIDE_EFFECT_KEY_CONFLICT"))
                observation = self._observation(request, decision, status="conflict", error_code="SIDE_EFFECT_KEY_CONFLICT")
                self._notify_observation(request, observation)
                self.db.commit()
                return observation
            if not effect_owned and effect_receipt.status in {"executing", "outcome_unknown"}:
                ledger = transition_tool_call(self.db, tenant_id=ledger.tenant_id, task_id=ledger.task_id,
                    tool_call_id=ledger.tool_call_id, expected_status=expected_status, next_status="outcome_unknown",
                    result_summary={"summary": "Provider outcome requires lookup"},
                    error_message="Provider outcome requires lookup", commit=False, max_attempts=1)
                observation = self._observation(request, decision, status="manual_review", error_code="SIDE_EFFECT_OUTCOME_UNKNOWN")
                self._notify_observation(request, observation)
                pause_for_manual_review(self.db, ledger, emit_event=request.on_observation is None,
                                        expected_task_claim_id=request.context.execution_claim_id)
                self.db.add(self._execution_outbox(request, decision, ledger,
                    normalized_arguments=normalized_arguments, result=dict(ledger.result_summary),
                    duration_ms=0, error_code="SIDE_EFFECT_OUTCOME_UNKNOWN"))
                self.db.commit()
                return observation
        effect_operation_key = effect_receipt.operation_key if effect_receipt is not None else None
        effect_receipt_id = effect_receipt.id if effect_receipt is not None else None
        replay_result = (MCPToolResult(request.tool_name, {},
            "success" if effect_receipt.status == "succeeded" else "failed", dict(effect_receipt.result or {}))
            if effect_receipt is not None and not effect_owned else None)
        execution_claim_id = str(uuid.uuid4())
        try:
            ledger = transition_tool_call(
                self.db,
                tenant_id=request.context.tenant_id,
                task_id=request.context.task_id,
                tool_call_id=request.tool_call_id,
                expected_status=expected_status,
                **({"expected_claim_id": previous_tool_claim} if recovering_read else {}),
                next_status="executing",
                execution_claim_id=execution_claim_id,
                task_execution_claim_id=request.context.execution_claim_id,
                commit=False,
            )
        except ToolCallStateConflict:
            return self._state_conflict_observation(request, decision)
        if request.on_intent is not None:
            request.on_intent(ledger)
        # 提交后再访问 ORM 对象会重新开启事务，工具 I/O 只使用已校验的任务快照。
        repository_reading = active_task.repository_reading
        # 执行认领、预算与意图检查点先持久化，实际工具 I/O 才能开始。
        self.db.commit()

        execution_arguments = dict(normalized_arguments)
        from app.services.codeagent_repository_execution import REPOSITORY_TOOLS
        if repository_reading and request.tool_name in REPOSITORY_TOOLS:
            execution_arguments[CODEAGENT_EXECUTION_CONTEXT_KEY] = {"binding_id": request.context.task_id}
        if request.tool_name == "readonly_sql_query" and was_human_approved:
            execution_arguments["human_confirmed"] = True
        if request.tool_name in SANDBOX_TOOL_NAMES:
            execution_arguments[CODEAGENT_EXECUTION_CONTEXT_KEY] = (
                self._sandbox_execution_context(request.context)
            )
        transport_failure = False
        archived_result = None
        try:
            if replay_result is not None:
                mcp_result = replay_result
            elif adapter is not None and adapter.send is not None:
                mcp_result = invoke_side_effect(adapter, request.tool_name, execution_arguments,
                                                request.context, effect_operation_key)
            elif request.tool_name == GET_TOOL_RESULT:
                mcp_result = self._read_saved_tool_result(request, execution_arguments)
            elif request.tool_name in ATTACHMENT_TOOLS:
                from app.services.codeagent_attachment_run import execute_attachment_tool
                mcp_result = execute_attachment_tool(self.db, request, execution_arguments)
            else:
                # 身份来自已经校验并认领的任务边界，不接受模型参数提供的内部元数据。
                with model_call_context(task_id=request.context.task_id,
                        tenant_id=request.context.tenant_id, tool_call_id=request.tool_call_id,
                        permission_tags=request.context.permission_tags,
                        execution_claim_id=request.context.execution_claim_id):
                    mcp_result = self.mcp_call(request.tool_name, execution_arguments)
            if (not isinstance(mcp_result, MCPToolResult) or mcp_result.tool_name != request.tool_name
                    or not isinstance(mcp_result.result, dict) or mcp_result.status not in {"success", "failed", "blocked"}):
                raise ValueError("Provider returned an invalid tool result")
            json.dumps(mcp_result.result, allow_nan=False)
        except Exception as exc:
            transport_failure = True
            raw_result = {"status": "failed", "summary": str(exc)}
            final_status = "failed"
            observation_status = "failed"
            error_code = "MCP_EXECUTION_FAILED"
        else:
            raw_result = dict(mcp_result.result)
            if request.tool_name != GET_TOOL_RESULT:
                raw_result.pop("result_archived", None)
                raw_result.pop("source_truncated", None)
                archived_result = validate_tool_result_archive(mcp_result.archived_result)
            final_status = "succeeded" if mcp_result.status == "success" else "failed"
            mcp_error_code = str(raw_result.get("error_code") or "").strip()
            if final_status == "succeeded":
                observation_status = "succeeded"
                error_code = None
            elif mcp_result.status == "blocked":
                observation_status = "blocked"
                error_code = mcp_error_code or "MCP_RESULT_BLOCKED"
                raw_result["status"] = "blocked"
                raw_result["error_code"] = error_code
            elif mcp_error_code == "MCP_INVALID_ARGUMENTS":
                observation_status = "invalid_arguments"
                error_code = mcp_error_code
            else:
                observation_status = "failed"
                error_code = "MCP_EXECUTION_FAILED"
        safe_rejections = {"sandbox_unknown_tool", "sandbox_patch_conflict", "sandbox_sensitive_path",
            "sandbox_path_blocked", "sandbox_path_readonly", "sandbox_invalid_arguments",
            "sandbox_context_missing", "sandbox_context_invalid", "sandbox_write_disabled", "sandbox_execution_disabled"}
        # MCP Client 的传输错误码位于 data，工具自身的错误码仍兼容顶层字段。
        remote_data = raw_result.get("data")
        remote_error = str(raw_result.get("error_code") or (
            remote_data.get("error_code") if isinstance(remote_data, dict) else None
        ) or "").casefold()
        remote_uncertainty = (remote_error.startswith("mcp_") and remote_error != "mcp_invalid_arguments") or remote_error in {
            "tool_timeout", "tool_response_lost", "provider_timeout", "unknown_outcome",
            "sandbox_transport_failed", "sandbox_timeout", "sandbox_execution_failed", "sandbox_output_limit"}
        unknown_effect = (effect_receipt is not None and effect_owned and final_status != "succeeded"
                          and (transport_failure or remote_uncertainty) and remote_error not in safe_rejections)
        if unknown_effect:
            # 传输中断不能证明副作用失败，保留未知事实并交由查询对账处理。
            final_status, observation_status, error_code = "outcome_unknown", "manual_review", "SIDE_EFFECT_OUTCOME_UNKNOWN"
            raw_result = {"summary": "Provider outcome is unknown; lookup or manual review is required."}
        definition = get_mcp_tool_definition(request.tool_name)
        configured_limit = get_runtime().settings.codeagent_mcp_max_result_bytes
        if repository_reading:
            configured_limit = min(configured_limit,
                max(256, (get_runtime().settings.codeagent_max_observation_bytes - 2048) // 2))
        tool_limit = definition.max_result_bytes if definition is not None else configured_limit
        max_result_bytes = min(tool_limit, configured_limit)
        result = bound_mcp_result_payload(raw_result, max_bytes=max_result_bytes)
        if result.get("error_code") == "repository_output_budget":
            final_status = observation_status = "failed"
            error_code = "repository_output_budget"
            archived_result = None
        if result.get("result_truncated") is True and raw_result.get("result_truncated") is not True:
            record_mcp_result_truncation(request.tool_name)
            if request.tool_name != GET_TOOL_RESULT and archived_result is None:
                archived_result = archive_tool_result(raw_result)
        persisted_result_trust = (
            trust_decision.result_trust
            if final_status == "succeeded" and trust_decision is not None
            else None
        )
        if persisted_result_trust == "blocked":
            result = {
                "status": "blocked",
                "summary": "Tool result was blocked by the trusted-data policy.",
            }
            observation_status = "blocked"
            error_code = "TOOL_RESULT_BLOCKED"
        if (observation_status == "blocked" or unknown_effect
                or (trust_decision is not None and trust_decision.result_trust == "blocked")):
            archived_result = None
        if archived_result is not None:
            archived_payload = json.loads(archived_result)
            marked_result = {**result, "result_archived": True, "source_truncated": (
                archived_payload.get("result_truncated") is True or archived_payload.get("output_truncated") is True
            )}
            if len(json.dumps(marked_result, ensure_ascii=False, sort_keys=True).encode("utf-8")) <= max_result_bytes:
                result = marked_result
        # 与意图持久化及对账流程保持相同锁顺序，迟到的提供方响应也遵循该顺序。
        active_task = self.db.query(CodeAgentTask).filter_by(id=request.context.task_id,
            tenant_id=request.context.tenant_id).populate_existing().with_for_update().one()
        owns_task = (not active_task.is_deleted and active_task.status in {"queued", "running"}
                     and active_task.cancel_requested_at is None
                     and not task_lease_expired(active_task)
                     and active_task.execution_claim_id == request.context.execution_claim_id)
        if effect_receipt_id is not None:
            effect_receipt = self.db.query(CodeAgentSideEffectReceipt).filter_by(id=effect_receipt_id,
                tenant_id=request.context.tenant_id).populate_existing().with_for_update().one()
        current_call = self.db.query(CodeAgentToolCall).filter_by(tenant_id=request.context.tenant_id,
            task_id=request.context.task_id, tool_call_id=request.tool_call_id).populate_existing().with_for_update().one()
        if current_call.execution_claim_id != execution_claim_id:
            self.db.rollback()
            return self._observation(request, decision, status="conflict", error_code="EXECUTION_CLAIM_LOST")
        if current_call.status in {"succeeded", "failed"}:
            # 发送结果返回期间，对账查询可能已经提交权威结果，应复用该结果。
            observation = self._terminal_observation(request, decision, current_call)
            if owns_task:
                self._notify_observation(request, observation)
            self.db.commit()
            return observation if owns_task else self._observation(
                request, decision, status="conflict", error_code="EXECUTION_CLAIM_LOST")
        result_expected_status = current_call.status if current_call.status in {"executing", "outcome_unknown"} else "executing"
        ledger = transition_tool_call(
            self.db,
            tenant_id=request.context.tenant_id,
            task_id=request.context.task_id,
            tool_call_id=request.tool_call_id,
            expected_status=result_expected_status,
            expected_claim_id=execution_claim_id,
            next_status=final_status,
            observation_status=observation_status,
            observation_error_code=error_code,
            result_summary=result,
            **({"archived_result": archived_result} if archived_result is not None else {}),
            result_trust=persisted_result_trust,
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
        if persisted_result_trust is not None and trust_decision is not None:
            self.db.add(
                self._classification_outbox(
                    request,
                    ledger,
                    trust_decision=trust_decision,
                )
            )
        if effect_receipt is not None and effect_owned:
            finish_side_effect(self.db, effect_receipt, ledger, status=final_status,
                               result=result, trust=persisted_result_trust,
                               error=None if final_status == "succeeded" else str(result.get("summary") or "failed"))
        observation = self._observation(request, decision, status=observation_status,
            result=dict(ledger.result_summary or {}), error_code=error_code, trust=ledger.result_trust,
            budget=(self._budget_payload(budget_check) if budget_check is not None else None),
            budget_approved=budget_approved)
        if not owns_task:
            # 保留提供方执行事实；只有当前 Worker 可以写检查点或暂停任务。
            self.db.commit()
            return self._observation(request, decision, status="conflict", error_code="EXECUTION_CLAIM_LOST")
        self._notify_observation(request, observation)
        if unknown_effect:
            pause_for_manual_review(self.db, ledger, emit_event=request.on_observation is None,
                                    expected_task_claim_id=request.context.execution_claim_id)
        self.db.commit()
        self.db.refresh(ledger)
        return observation

    def _read_saved_tool_result(self, request: ToolCallRequest, arguments: dict[str, object]) -> MCPToolResult:
        context = request.context
        source = self.db.query(CodeAgentToolCall).filter_by(
            tenant_id=context.tenant_id, task_id=context.task_id, session_id=context.session_id,
            requested_by=context.requested_by, tool_call_id=arguments["tool_call_id"],
        ).one_or_none()
        unavailable = {"error_code": "TOOL_RESULT_UNAVAILABLE", "summary": "Saved tool result is unavailable."}
        if (source is None or source.tool_name == GET_TOOL_RESULT or source.status not in {"succeeded", "failed"}
                or source.observation_status == "blocked" or source.result_trust == "blocked"):
            return MCPToolResult(GET_TOOL_RESULT, arguments, "failed", unavailable)
        agent = get_agent_profile(context.agent_name)
        access = resolve_role_tool_access(self.policy, context.user_role, agent, source.tool_name)
        tags = evaluate_permission_tags(self.policy, access.domain, context.permission_tags)
        if not tags.allowed or access.action == "deny" or (access.action == "ask" and source.permission_action != "ask"):
            return MCPToolResult(GET_TOOL_RESULT, arguments, "failed", unavailable)

        safe = (json.loads(source.archived_result) if source.archived_result is not None
                else safe_tool_observation(dict(source.result_summary or {})))
        content = json.dumps(safe, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        cursor = int(arguments.get("cursor", 0))
        limit = int(arguments.get("limit", 512))
        if cursor >= len(content):
            return MCPToolResult(GET_TOOL_RESULT, arguments, "failed", {
                "error_code": "TOOL_RESULT_CURSOR_OUT_OF_RANGE", "summary": "The cursor is past the saved result.",
            })
        page = {
            "source_tool_call_id": source.tool_call_id,
            "source_tool_name": source.tool_name,
            "source_status": source.observation_status or source.status,
            "source_truncated": safe.get("result_truncated") is True or safe.get("output_truncated") is True,
        }
        end = min(cursor + limit, len(content))
        max_bytes = get_runtime().settings.codeagent_mcp_max_result_bytes
        # 返回页本身也必须适配 MCP 限制，游标只越过实际返回的内容。
        while end > cursor:
            page.update(content=content[cursor:end], next_cursor=end if end < len(content) else None)
            if len(json.dumps(page, ensure_ascii=False).encode("utf-8")) <= max_bytes:
                return MCPToolResult(GET_TOOL_RESULT, arguments, "success", page)
            end = cursor + (end - cursor) // 2
        return MCPToolResult(GET_TOOL_RESULT, arguments, "failed", {
            "error_code": "TOOL_RESULT_PAGE_TOO_LARGE", "summary": "The result boundary is too small for this page.",
        })

    # 将预算检查结果转换为公开观察与审批可用的用量载荷。
    @staticmethod
    def _budget_payload(check: BudgetCheck) -> dict[str, object]:
        return {
            "policy_version": check.policy_version,
            "usages": [usage.as_dict() for usage in check.usages],
            "exceeded": [usage.as_dict() for usage in check.exceeded],
        }

    # 根据首个超额预算生成拒绝或需审批的原因说明。
    @staticmethod
    def _budget_reason(check: BudgetCheck) -> str:
        usage = check.exceeded[0]
        action = "requires explicit approval" if check.requires_approval else "is denied"
        return (
            f"Budget {usage.bucket_name} {action}: "
            f"used {usage.used}, requested {usage.requested}, "
            f"limit {usage.limit} {usage.unit}."
        )

    # 在策略失效等执行前异常下持久化拒绝状态和观察，阻止实际工具发送。
    def _deny_before_execution(
        self,
        request: ToolCallRequest,
        decision: ToolPolicyDecision,
        ledger: CodeAgentToolCall,
        *,
        expected_status: str,
        error_code: str,
        reason: str,
    ) -> ToolObservation:
        denied_decision = replace(
            decision,
            permission_action="deny",
            requires_human_confirm=False,
            reason=reason,
            error_code=error_code,
            decision_escalated=True,
        )
        try:
            ledger = transition_tool_call(
                self.db,
                tenant_id=request.context.tenant_id,
                task_id=request.context.task_id,
                tool_call_id=request.tool_call_id,
                expected_status=expected_status,
                **({"expected_claim_id": ledger.execution_claim_id} if expected_status == "executing" else {}),
                next_status="denied",
                result_summary={"status": "denied", "summary": reason},
                commit=False,
            )
        except ToolCallStateConflict:
            return self._state_conflict_observation(request, denied_decision)
        observation = self._observation(
            request,
            denied_decision,
            status="permission_denied",
            result=dict(ledger.result_summary or {}),
            error_code=error_code,
        )
        self._notify_observation(request, observation)
        self.db.commit()
        return observation

    # 检查调用身份字段、长度与参数容器，尽早拒绝无效请求封套。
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

    # 缓存工具 JSON Schema 校验器，并返回排序后首个参数错误。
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

    # 缓存并核对任务持久化的租户、会话、用户、Agent 和权限标签。
    def _context_matches_task(self, context: ToolCallContext) -> bool:
        persisted = self._task_context_cache.get(context.task_id)
        if context.task_id not in self._task_context_cache:
            row = self.db.query(CodeAgentTask, CodeAgentAttachmentTask.task_id).outerjoin(
                CodeAgentAttachmentTask, CodeAgentAttachmentTask.task_id == CodeAgentTask.id,
            ).filter(CodeAgentTask.id == context.task_id).one_or_none()
            task, attachment_task_id = row if row is not None else (None, None)
            persisted = (
                task.tenant_id,
                task.session_id,
                task.requested_by,
                task.agent_name,
                frozenset(task.permission_tags or []),
                task.parent_task_id,
                task.sandbox_binding_id,
                attachment_task_id is not None,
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

    # 从已验证的任务缓存构造沙箱绑定信息，避免使用模型提供的执行上下文。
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

    # 合并 RBAC、可信数据和预算策略版本，使幂等调用绑定完整治理配置。
    def _effective_policy_version(
        self,
        trust_policy_version: str,
        budget_policy_version: str,
    ) -> str:
        if trust_policy_version == "off" and budget_policy_version == "off":
            return self.policy_version
        encoded = json.dumps(
            {
                "rbac": self.policy_version,
                "trusted_data": trust_policy_version,
                "budget": budget_policy_version,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    # 将请求身份、参数、策略版本和信任边界纳入决策缓存键。
    @staticmethod
    def _decision_cache_key(
        request: ToolCallRequest,
        *,
        effective_policy_version: str,
        context_trust: ContextTrustState,
    ) -> tuple[object, ...]:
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
            effective_policy_version,
            context_trust.context_is_trusted,
            context_trust.boundary_tool_call_id,
            context_trust.boundary_tool_name,
            context_trust.ledger_updated_at,
        )

    # 为格式或边界校验失败构造明确拒绝的统一决策。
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

    # 对参数脱敏后构造策略决策审计意图，随调用账本一并提交。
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
                    **({"constraint_ids": list(decision.constraint_ids)} if decision.constraint_ids else {}),
                    "permission_action": decision.permission_action,
                    "requires_human_confirm": decision.requires_human_confirm,
                    "reason": decision.reason,
                    "context_is_trusted": decision.context_is_trusted,
                    "context_boundary_tool_call_id": (
                        decision.context_boundary_tool_call_id
                    ),
                    "context_boundary_tool_name": decision.context_boundary_tool_name,
                    "decision_escalated": decision.decision_escalated,
                },
            },
            status="pending",
            attempt_count=0,
            available_at=datetime.now(timezone.utc),
        )

    # 对执行参数与结果脱敏，构造含耗时和错误码的执行审计意图。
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

    # 构造结果可信度分类的审计意图，记录分类原因与策略版本。
    @staticmethod
    def _classification_outbox(
        request: ToolCallRequest,
        ledger: CodeAgentToolCall,
        *,
        trust_decision: TrustedDataDecision,
    ) -> CodeAgentAuditOutbox:
        return CodeAgentAuditOutbox(
            tenant_id=request.context.tenant_id,
            permission_tags=list(request.context.permission_tags),
            aggregate_type="tool_call",
            aggregate_id=ledger.id,
            event_type="tool_result_classified",
            payload={
                "tool_name": request.tool_name,
                "requested_by": request.context.requested_by,
                "task_id": request.context.task_id,
                "session_id": request.context.session_id,
                "action": "classify_result",
                "risk_level": "trust",
                "status": trust_decision.result_trust,
                "input_summary": {"tool_call_id": request.tool_call_id},
                "output_summary": {
                    "result_trust": trust_decision.result_trust,
                    "reason": trust_decision.reason,
                    "policy_version": trust_decision.policy_version,
                },
            },
            status="pending",
            attempt_count=0,
            available_at=datetime.now(timezone.utc),
        )

    # 将已有账本状态还原为观察，复用已执行结果并保留确认或对账要求。
    def _terminal_observation(
        self,
        request: ToolCallRequest,
        decision: ToolPolicyDecision,
        ledger: CodeAgentToolCall,
    ) -> ToolObservation | None:
        if ledger.status == "outcome_unknown":
            return self._observation(request, decision, status="manual_review",
                result=dict(ledger.result_summary or {}), error_code="SIDE_EFFECT_OUTCOME_UNKNOWN")
        if ledger.status in {"succeeded", "failed"}:
            # Trusted columns are written atomically with the terminal ledger state.
            # Legacy/reconciled rows lack them: use only ledger state and policy trust,
            # never an untrusted business status/error_code to reconstruct execution.
            status = ledger.observation_status
            error_code = ledger.observation_error_code
            if status is None:
                status = ledger.status
                error_code = "MCP_EXECUTION_FAILED" if status == "failed" else None
                if ledger.result_trust == "blocked":
                    status, error_code = "blocked", "TOOL_RESULT_BLOCKED"
            return self._observation(
                request, decision, status=status,
                result=dict(ledger.result_summary or {}),
                error_code=error_code, trust=ledger.result_trust,
            )
        if ledger.status == "denied":
            result = dict(ledger.result_summary or {})
            budget_gate = result.get("budget_gate")
            return self._observation(
                request,
                decision,
                status="permission_denied",
                result=result,
                error_code=("BUDGET_EXCEEDED" if isinstance(budget_gate, dict) else ledger.observation_error_code),
                budget=(dict(budget_gate) if isinstance(budget_gate, dict) else None),
            )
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
            result = dict(ledger.result_summary or {})
            budget_gate = result.get("budget_gate")
            return self._observation(
                request,
                decision,
                status="waiting_confirmation",
                result=result,
                error_code=(
                    "BUDGET_APPROVAL_REQUIRED"
                    if isinstance(budget_gate, dict)
                    else None
                ),
                budget=(dict(budget_gate) if isinstance(budget_gate, dict) else None),
            )
        return None

    # 回滚竞争失败的事务，并返回统一工具状态冲突观察。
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

    # 将治理决策、执行状态、可信来源和预算信息组装为统一工具观察。
    @staticmethod
    def _observation(
        request: ToolCallRequest,
        decision: ToolPolicyDecision,
        *,
        status: str,
        result: dict[str, object] | None = None,
        error_code: str | None = None,
        requires_human_confirm: bool | None = None,
        trust: str | None = None,
        budget: dict[str, object] | None = None,
        budget_approved: bool = False,
    ) -> ToolObservation:
        context_sensitive_origin = None
        if decision.context_boundary_tool_call_id and decision.context_boundary_tool_name:
            context_sensitive_origin = {
                "tool_call_id": decision.context_boundary_tool_call_id,
                "tool_name": decision.context_boundary_tool_name,
            }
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
            trust=trust,
            context_is_trusted=decision.context_is_trusted,
            context_sensitive_origin=context_sensitive_origin,
            decision_escalated=decision.decision_escalated,
            budget=(dict(budget) if budget is not None else None),
            budget_approved=budget_approved,
        )
