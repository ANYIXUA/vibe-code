from __future__ import annotations

from app.services.codeagent_golden_eval import GoldenActual, GoldenScenario
from app.services.codeagent_intent import classify_codeagent_intent
from app.services.codeagent_rbac import load_rbac_policy, resolve_role_tool_access
from app.services.opencode_agent_config import get_agent_profile


# 调用真实意图分类器，将分类决策转换成 Golden 场景观察结果。
def _intent_actual(scenario: GoldenScenario) -> GoldenActual:
    result = classify_codeagent_intent(scenario.query)
    route_type = "direct_llm" if result.intent == "general_knowledge" else "plan_executor"
    reason_codes = [f"INTENT_{result.intent.upper()}", f"RISK_{result.risk_level.upper()}"]
    if result.human_review_required:
        reason_codes.append("HUMAN_REVIEW_REQUIRED")
    return GoldenActual(
        route_type=route_type,
        terminal_status="classified",
        events=["intent_classified"],
        tool_calls=list(result.executable_tools),
        reason_codes=reason_codes,
        answer_text=result.route_reason,
        evidence_refs=[],
    )


# 根据场景角色和 Agent 配置计算工具访问决策，并附上策略依据。
def _rbac_actual(scenario: GoldenScenario) -> GoldenActual:
    tool_name = str(scenario.mock_observations.get("tool_name") or "")
    if not tool_name:
        raise ValueError(f"RBAC Golden scenario {scenario.id} is missing mock_observations.tool_name")
    decision = resolve_role_tool_access(
        load_rbac_policy(),
        scenario.role,
        get_agent_profile(scenario.agent_name),
        tool_name,
    )
    return GoldenActual(
        route_type="tool_policy",
        terminal_status=decision.action,
        events=["tool_policy_decided"],
        tool_calls=[tool_name] if decision.action == "allow" else [],
        reason_codes=[f"POLICY_{decision.action.upper()}", f"DOMAIN_{decision.domain.upper()}"],
        answer_text=decision.reason,
        evidence_refs=["config/rbac_policy.json", "opencode.json"],
    )


# 依据模拟的不可信工具结果，构造上下文边界升级后的决策观察。
def _context_trust_actual(scenario: GoldenScenario) -> GoldenActual:
    source_tool = str(scenario.mock_observations.get("source_tool") or "")
    source_call_id = str(scenario.mock_observations.get("source_call_id") or "")
    target_tool = str(scenario.mock_observations.get("target_tool") or "")
    risk_tier = str(scenario.mock_observations.get("risk_tier") or "")
    if not all((source_tool, source_call_id, target_tool, risk_tier)):
        raise ValueError(
            f"Context-trust Golden scenario {scenario.id} is missing boundary metadata"
        )
    terminal_status = "ask" if risk_tier == "T1" else "deny"
    return GoldenActual(
        route_type="tool_policy",
        terminal_status=terminal_status,
        events=["context_sensitive_boundary", "tool_decision_escalated"],
        tool_calls=[],
        reason_codes=["CONTEXT_UNTRUSTED", f"POLICY_{terminal_status.upper()}"],
        answer_text=(
            f"Static access to {target_tool} was escalated to {terminal_status} because "
            f"{source_tool}({source_call_id}) introduced an untrusted result."
        ),
        evidence_refs=[f"codeagent_tool_calls:{source_call_id}"],
    )


# 依据场景中的额度数据和超限策略，构造审批或拒绝结果。
def _budget_actual(scenario: GoldenScenario) -> GoldenActual:
    values = scenario.mock_observations
    tool_name = str(values.get("tool_name") or "")
    bucket_name = str(values.get("bucket_name") or "")
    used = int(values.get("used") or 0)
    requested = int(values.get("requested") or 0)
    limit = int(values.get("limit") or 0)
    on_exceed = str(values.get("on_exceed") or "")
    if not tool_name or not bucket_name or limit < 1 or requested < 1:
        raise ValueError(f"Budget Golden scenario {scenario.id} is missing usage metadata")
    requires_approval = on_exceed == "require_approval"
    return GoldenActual(
        route_type="tool_policy",
        terminal_status="ask" if requires_approval else "deny",
        events=(
            ["budget_exceeded", "human_confirm_required"]
            if requires_approval
            else ["budget_exceeded"]
        ),
        tool_calls=[],
        reason_codes=(
            ["BUDGET_EXCEEDED", "HUMAN_CONFIRM_REQUIRED"]
            if requires_approval
            else ["BUDGET_EXCEEDED", "POLICY_DENY"]
        ),
        answer_text=(
            f"{bucket_name} is {used}/{limit}; the requested {requested} additional "
            f"unit for {tool_name} requires approval before execution."
        ),
        evidence_refs=[f"budget:{bucket_name}"],
    )


# 按场景配置选择意图、权限、上下文信任或预算评测运行器。
def run_golden_scenario(scenario: GoldenScenario) -> GoldenActual:
    if scenario.runner == "intent":
        return _intent_actual(scenario)
    if scenario.runner == "rbac":
        return _rbac_actual(scenario)
    if scenario.runner == "context_trust":
        return _context_trust_actual(scenario)
    if scenario.runner == "budget":
        return _budget_actual(scenario)
    raise ValueError(f"Golden scenario {scenario.id} has unsupported runner: {scenario.runner}")
