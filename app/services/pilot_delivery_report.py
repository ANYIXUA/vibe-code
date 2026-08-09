from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.runtime import get_runtime
from app.services.commercial_readiness import (
    DEFAULT_PILOT_READINESS_GATE_PATH,
    evaluate_pilot_readiness,
)


REPORT_SCHEMA = "codeagent.deepresearch_delivery_report.v1"


def build_pilot_delivery_report(
    settings: Settings | None = None,
    *,
    root: str | Path = ".",
    gate_path: str | Path = DEFAULT_PILOT_READINESS_GATE_PATH,
) -> dict[str, Any]:
    """Build the current DeepResearch readiness report from the active gate."""

    active_settings = settings or get_runtime().settings
    readiness = evaluate_pilot_readiness(active_settings, root=root, gate_path=gate_path)
    checks = list(readiness["checks"])

    blockers = [_summarize_check(check) for check in checks if check["status"] == "blocked"]
    warnings = [_summarize_check(check) for check in checks if check["status"] == "warning"]
    passed = [_summarize_check(check) for check in checks if check["status"] == "passed"]

    return {
        "schema": REPORT_SCHEMA,
        "generated_at": datetime.now(UTC).isoformat(),
        "status": readiness["status"],
        "ready_for_pilot": readiness["status"] == "pilot_ready",
        "score": readiness["score"],
        "minimum_score": readiness["minimum_score"],
        "executive_summary": _executive_summary(readiness),
        "blockers": blockers,
        "warnings": warnings,
        "passed": passed,
        "evidence_matrix": [_evidence_row(check) for check in checks],
        "next_actions": [_next_action(check) for check in checks if check["status"] != "passed"],
        "talking_points": _talking_points(readiness, blockers, warnings),
    }


def render_delivery_report_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# CodeAgent DeepResearch Readiness Report",
        "",
        "## Current Status",
        "",
        f"- status: `{report['status']}`",
        f"- score: {report['score']}/{report['minimum_score']}",
        f"- ready_for_pilot: `{report['ready_for_pilot']}`",
        f"- summary: {report['executive_summary']}",
        "",
        "## Blockers",
        "",
    ]
    lines.extend(_markdown_items(report["blockers"], empty="No blockers."))
    lines.extend(["", "## Warnings", ""])
    lines.extend(_markdown_items(report["warnings"], empty="No warnings."))
    lines.extend(["", "## Evidence Matrix", ""])
    for item in report["evidence_matrix"]:
        evidence = ", ".join(item["evidence"]) if item["evidence"] else "none"
        missing = ", ".join(item["missing_evidence"]) if item["missing_evidence"] else "none"
        lines.append(f"- `{item['id']}`: {item['status']}; evidence: {evidence}; missing: {missing}")
    lines.extend(["", "## Next Actions", ""])
    lines.extend(_markdown_items(report["next_actions"], title_key="action", empty="No pending actions."))
    lines.extend(["", "## Talking Points", ""])
    for item in report["talking_points"]:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)


def _summarize_check(check: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": check["id"],
        "title": check["title"],
        "status": check["status"],
        "required_for_pilot": check["required_for_pilot"],
        "summary": check["summary"],
        "next_action": check["next_action"],
    }


def _evidence_row(check: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": check["id"],
        "title": check["title"],
        "status": check["status"],
        "evidence": check["evidence"],
        "missing_evidence": check["missing_evidence"],
    }


def _next_action(check: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": check["id"],
        "title": check["title"],
        "status": check["status"],
        "action": check["next_action"],
    }


def _executive_summary(readiness: dict[str, Any]) -> str:
    status = readiness["status"]
    if status == "pilot_ready":
        return "DeepResearch retrieval, tool governance, RBAC, and model governance have the required evidence."
    if status == "blocked":
        return "At least one required DeepResearch readiness check is blocked."
    return "Core workflow evidence exists, but optional controls or evidence still need hardening."


def _talking_points(
    readiness: dict[str, Any],
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> list[str]:
    points = [
        "The project is now positioned around a DeepResearch retrieval subgraph rather than one-shot retrieval.",
        f"Readiness status is {readiness['status']} with score {readiness['score']}/{readiness['minimum_score']}.",
    ]
    if blockers:
        points.append("Required blockers must be resolved before treating the current environment as pilot-ready.")
    if warnings:
        points.append("Warnings are hardening items, not blockers for the core DeepResearch workflow.")
    return points


def _markdown_items(items: list[dict[str, Any]], *, title_key: str = "title", empty: str) -> list[str]:
    if not items:
        return [f"- {empty}"]
    lines: list[str] = []
    for item in items:
        title = item[title_key]
        detail = item.get("summary") or item.get("next_action") or ""
        suffix = f": {detail}" if detail else ""
        lines.append(f"- `{item['id']}` {title}{suffix}")
    return lines
