from pathlib import Path

from app.services.commercial_readiness import load_readiness_gate


ROOT = Path(__file__).resolve().parents[1]
GATE_PATH = ROOT / "config" / "pilot_readiness_gate.json"
REMOVED_FIXED_WORKFLOW_PATHS = {
    "app/services/codeagent_workflow.py",
    "app/services/codeagent_plan_executor.py",
    "tests/test_codeagent_workflow.py",
    "tests/test_codeagent_plan_executor.py",
}


def test_required_readiness_evidence_paths_exist() -> None:
    gate = load_readiness_gate(GATE_PATH)
    required_paths = {
        str(path)
        for check in gate.checks
        if check.get("required_for_pilot")
        for path in check.get("evidence_paths", [])
    }

    missing_paths = sorted(path for path in required_paths if not (ROOT / path).exists())

    assert missing_paths == []


def test_readiness_gate_does_not_reference_removed_fixed_workflow() -> None:
    gate = load_readiness_gate(GATE_PATH)
    configured_paths = {
        str(path)
        for check in gate.checks
        for path in check.get("evidence_paths", [])
    }

    assert configured_paths.isdisjoint(REMOVED_FIXED_WORKFLOW_PATHS)
