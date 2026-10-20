from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.runtime import get_runtime
from app.services.commercial_readiness import DEFAULT_PILOT_READINESS_GATE_PATH
from app.services.pilot_delivery_report import build_pilot_delivery_report


PACKAGE_SCHEMA = "codeagent.deepresearch_acceptance_package.v1"

OWNER_ROLES = {
    "plan_executor": "platform owner / engineering owner",
    "tool_governance": "security owner / platform owner",
    "rag_quality_gate": "knowledge owner / engineering owner",
    "deepresearch_retrieval": "knowledge owner / engineering owner",
    "user_rbac": "security owner / IAM owner",
    "model_governance": "platform owner / model gateway owner",
}

STAKEHOLDERS = [
    {"role": "platform owner", "responsibility": "Confirm workflow, persistence, and operational boundaries."},
    {"role": "knowledge owner", "responsibility": "Confirm retrieval evidence quality and gap handling."},
    {"role": "security owner", "responsibility": "Confirm RBAC, SQL safety, tool permissions, and audit trail."},
    {"role": "model owner", "responsibility": "Confirm model gateway controls, redaction, budget, and fallback policy."},
]


# 将当前就绪报告转成验收项、阻断原因和待签署清单。
def build_pilot_acceptance_package(
    settings: Settings | None = None,
    *,
    root: str | Path = ".",
    gate_path: str | Path = DEFAULT_PILOT_READINESS_GATE_PATH,
) -> dict[str, Any]:
    """将当前就绪报告转换为简洁的验收包。"""

    active_settings = settings or get_runtime().settings
    delivery_report = build_pilot_delivery_report(active_settings, root=root, gate_path=gate_path)
    acceptance_items = [_acceptance_item(row, delivery_report) for row in delivery_report["evidence_matrix"]]
    no_go_reasons = [
        f"{item['title']}: {item['evidence_required']}"
        for item in acceptance_items
        if item["acceptance_result"] == "blocked"
    ]
    pending_evidence = [
        f"{item['title']}: {item['evidence_required']}"
        for item in acceptance_items
        if item["acceptance_result"] == "needs_evidence"
    ]

    go_no_go = "go" if delivery_report["ready_for_pilot"] and not no_go_reasons else "no_go"
    return {
        "schema": PACKAGE_SCHEMA,
        "generated_at": datetime.now(UTC).isoformat(),
        "status": delivery_report["status"],
        "score": delivery_report["score"],
        "minimum_score": delivery_report["minimum_score"],
        "go_no_go": go_no_go,
        "ready_for_signoff": go_no_go == "go",
        "acceptance_items": acceptance_items,
        "stakeholders": STAKEHOLDERS,
        "no_go_reasons": no_go_reasons,
        "pending_evidence": pending_evidence,
        "signoff_template": _signoff_template(go_no_go),
    }


# 将验收包渲染为包含决策、证据、责任人及签署模板的 Markdown。
def render_acceptance_package_markdown(package: dict[str, Any]) -> str:
    lines = [
        "# CodeAgent DeepResearch Acceptance Package",
        "",
        "## Decision",
        "",
        f"- go_no_go: `{package['go_no_go']}`",
        f"- status: `{package['status']}`",
        f"- score: {package['score']}/{package['minimum_score']}",
        f"- ready_for_signoff: `{package['ready_for_signoff']}`",
        "",
        "## No-Go Reasons",
        "",
    ]
    lines.extend(_simple_list(package["no_go_reasons"], "No no-go reasons."))
    lines.extend(["", "## Pending Evidence", ""])
    lines.extend(_simple_list(package["pending_evidence"], "No pending evidence."))
    lines.extend(["", "## Acceptance Items", ""])
    for item in package["acceptance_items"]:
        lines.append(
            f"- `{item['id']}` {item['title']}: {item['acceptance_result']}; "
            f"owner: {item['owner_role']}; evidence: {item['evidence_required']}"
        )
    lines.extend(["", "## Stakeholders", ""])
    for stakeholder in package["stakeholders"]:
        lines.append(f"- {stakeholder['role']}: {stakeholder['responsibility']}")
    lines.extend(["", "## Signoff Template", "", package["signoff_template"], ""])
    return "\n".join(lines)


# 将证据矩阵行映射为验收结果，并补充责任角色与所需证据。
def _acceptance_item(evidence_row: dict[str, Any], delivery_report: dict[str, Any]) -> dict[str, Any]:
    check = _check_by_id(delivery_report, str(evidence_row["id"]))
    status = str(evidence_row["status"])
    return {
        "id": evidence_row["id"],
        "title": evidence_row["title"],
        "status": status,
        "acceptance_result": _acceptance_result(status),
        "owner_role": OWNER_ROLES.get(str(evidence_row["id"]), "project owner"),
        "signoff_required": bool(check.get("required_for_pilot") or status != "passed"),
        "evidence": evidence_row["evidence"],
        "missing_evidence": evidence_row["missing_evidence"],
        "evidence_required": _evidence_required(check, evidence_row),
    }


# 从交付报告各状态分组查找检查项，无命中时返回补证据兜底项。
def _check_by_id(delivery_report: dict[str, Any], check_id: str) -> dict[str, Any]:
    for group in ("blockers", "warnings", "passed"):
        for item in delivery_report[group]:
            if item["id"] == check_id:
                return item
    return {"id": check_id, "required_for_pilot": False, "next_action": "Add acceptance evidence."}


# 将检查状态映射为已接受、阻断或待补证据的验收结果。
def _acceptance_result(status: str) -> str:
    if status == "passed":
        return "accepted"
    if status == "blocked":
        return "blocked"
    return "needs_evidence"


# 优先列出缺失文件，否则使用检查项后续行动作为验收证据要求。
def _evidence_required(check: dict[str, Any], evidence_row: dict[str, Any]) -> str:
    missing = list(evidence_row.get("missing_evidence") or [])
    if missing:
        return "Add missing evidence: " + ", ".join(str(item) for item in missing)
    return str(check.get("next_action") or "Keep current evidence and complete owner signoff.")


# 生成包含当前决策和签署信息占位字段的模板。
def _signoff_template(go_no_go: str) -> str:
    return "\n".join(
        [
            f"- decision: {go_no_go}",
            "- signer:",
            "- role:",
            "- signed_at:",
            "- notes:",
            "- evidence_links:",
        ]
    )


# 将普通文本列表转换为 Markdown 条目，并处理空列表说明。
def _simple_list(items: list[str], empty: str) -> list[str]:
    if not items:
        return [f"- {empty}"]
    return [f"- {item}" for item in items]
