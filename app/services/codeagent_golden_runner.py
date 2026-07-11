from __future__ import annotations

from app.services.codeagent_golden_eval import GoldenActual, GoldenScenario
from app.services.codeagent_intent import classify_codeagent_intent
from app.services.codeagent_rbac import load_rbac_policy, resolve_role_tool_access
from app.services.opencode_agent_config import get_agent_profile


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


def run_golden_scenario(scenario: GoldenScenario) -> GoldenActual:
    if scenario.runner == "intent":
        return _intent_actual(scenario)
    if scenario.runner == "rbac":
        return _rbac_actual(scenario)
    raise ValueError(f"Golden scenario {scenario.id} has unsupported runner: {scenario.runner}")
