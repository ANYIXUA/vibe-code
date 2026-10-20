from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.runtime import get_runtime
from app.services.codeagent_rbac import evaluate_rbac_readiness
from app.services.model_gateway import evaluate_model_governance


DEFAULT_PILOT_READINESS_GATE_PATH = Path("config/pilot_readiness_gate.json")


@dataclass(frozen=True)
class PilotReadinessGate:
    minimum_score: int
    checks: list[dict[str, Any]]


# 从门禁 JSON 读取试点评分阈值和检查项定义。
def load_readiness_gate(path: str | Path = DEFAULT_PILOT_READINESS_GATE_PATH) -> PilotReadinessGate:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return PilotReadinessGate(
        minimum_score=int(raw.get("minimum_score", 75)),
        checks=list(raw.get("checks", [])),
    )


# 按项目根目录检查证据路径，分别记录存在和缺失的文件。
def _path_evidence_status(root: Path, evidence_paths: list[str]) -> tuple[bool, list[str], list[str]]:
    existing: list[str] = []
    missing: list[str] = []
    for relative_path in evidence_paths:
        if (root / relative_path).exists():
            existing.append(relative_path)
        else:
            missing.append(relative_path)
    return not missing, existing, missing


# 结合证据文件及实际 RBAC、模型治理配置评定检查项状态。
def _dynamic_check_status(check_id: str, settings: Settings, paths_ok: bool, root: Path) -> tuple[str, str, str]:
    if check_id in {"plan_executor", "tool_governance", "rag_quality_gate", "deepresearch_retrieval"}:
        if paths_ok:
            return "passed", "核心证据文件齐全。", "保持回归测试和门禁常态化。"
        return "blocked", "缺少核心证据文件。", "补齐缺失源码、配置、文档或测试。"

    if check_id == "user_rbac":
        rbac = evaluate_rbac_readiness(settings, root=root)
        if rbac["ready_for_pilot"]:
            return "passed", "用户级 RBAC 策略已启用。", "保留角色矩阵和越权拦截测试证据。"
        return (
            "warning",
            "当前已有 Agent Profile 工具边界，但用户级 RBAC 策略未启用或未通过校验。",
            "配置 RBAC_POLICY_PATH，并设置 RBAC_ENFORCED=true。",
        )

    if check_id == "model_governance":
        governance = evaluate_model_governance(settings)
        if governance["ready_for_pilot"]:
            return "passed", "模型网关治理策略已配置。", "保留模型调用审计、预算和降级证据。"
        return (
            "warning",
            "模型可走本地降级报告，但真实模型网关治理策略未完全配置。",
            "配置模型脱敏、token 上限、预算、熔断、审计和降级策略。",
        )

    if paths_ok:
        return "passed", "证据文件齐全。", "持续维护。"
    return "warning", "证据文件不完整。", "补齐证据文件。"


# 汇总加权得分和必需阻断项，生成当前配置与证据下的试点就绪报告。
def evaluate_pilot_readiness(
    settings: Settings | None = None,
    *,
    root: str | Path = ".",
    gate_path: str | Path = DEFAULT_PILOT_READINESS_GATE_PATH,
) -> dict[str, Any]:
    active_settings = settings or get_runtime().settings
    root_path = Path(root)
    gate = load_readiness_gate(gate_path if Path(gate_path).is_absolute() else root_path / gate_path)

    checks: list[dict[str, Any]] = []
    total_weight = 0.0
    earned_weight = 0.0
    has_required_blocker = False

    for check in gate.checks:
        evidence_paths = [str(path) for path in check.get("evidence_paths", [])]
        paths_ok, existing, missing = _path_evidence_status(root_path, evidence_paths)
        status, summary, next_action = _dynamic_check_status(str(check["id"]), active_settings, paths_ok, root_path)
        weight = float(check.get("weight", 0))
        total_weight += weight
        if status == "passed":
            earned_weight += weight
        elif status == "warning":
            earned_weight += weight * 0.5
        if check.get("required_for_pilot") and status == "blocked":
            has_required_blocker = True

        checks.append(
            {
                "id": str(check["id"]),
                "title": str(check.get("title") or check["id"]),
                "category": str(check.get("category") or "general"),
                "status": status,
                "weight": int(weight),
                "required_for_pilot": bool(check.get("required_for_pilot")),
                "summary": summary,
                "next_action": next_action,
                "evidence": existing,
                "missing_evidence": missing,
            }
        )

    score = round((earned_weight / max(total_weight, 1.0)) * 100)
    if has_required_blocker:
        status = "blocked"
    elif score >= gate.minimum_score:
        status = "pilot_ready"
    else:
        status = "needs_hardening"

    return {
        "status": status,
        "score": score,
        "minimum_score": gate.minimum_score,
        "summary": _summary_for_status(status),
        "checks": checks,
    }


# 根据试点就绪状态生成面向交付的中文结论。
def _summary_for_status(status: str) -> str:
    if status == "pilot_ready":
        return "当前核心链路可进入受控试点，但仍需保留人工确认、审计和灰度范围。"
    if status == "blocked":
        return "存在试点硬阻断项，不能把当前环境当作可交付试点环境。"
    return "核心链路已具备，但仍需要补强后再进入试点。"
