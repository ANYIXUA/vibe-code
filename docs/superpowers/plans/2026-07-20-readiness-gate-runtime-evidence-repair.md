# Readiness Gate Runtime Evidence Repair Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace deleted fixed-workflow readiness evidence with current `dynamic-agent-v1` evidence while preserving the existing scoring and compatibility contract.

**Architecture:** Keep `commercial_readiness.py` unchanged and treat `config/pilot_readiness_gate.json` as the evidence manifest. Add a focused configuration contract test that fails on missing required evidence and removed fixed-workflow paths, then update only the manifest entries and one user-facing title.

**Tech Stack:** Python 3.11, pytest, JSON readiness configuration, PowerShell commands on Windows.

## Global Constraints

- Preserve all readiness check IDs, weights, `required_for_pilot` values, `minimum_score`, and evaluator logic.
- Keep RBAC and model-governance dynamic warnings unchanged.
- Do not modify Agent Runtime, Worker, DeepResearch, RBAC, or model gateway behavior.
- Use the repository `.venv` interpreter for all Python verification commands.

---

### Task 1: Replace stale readiness evidence with current runtime evidence

**Files:**
- Create: `tests/test_commercial_readiness_config.py`
- Modify: `config/pilot_readiness_gate.json`

**Interfaces:**
- Consumes: `load_readiness_gate(path: str | Path) -> PilotReadinessGate` from `app.services.commercial_readiness`.
- Produces: A default readiness manifest whose required evidence paths exist and which contains no deleted fixed-workflow evidence.

- [ ] **Step 1: Write the failing configuration contract tests**

Create `tests/test_commercial_readiness_config.py` with:

```python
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
```

- [ ] **Step 2: Run the tests and verify the red state**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' tests/test_commercial_readiness_config.py -q
```

Expected: two assertion failures. The first lists `app/services/codeagent_workflow.py` and `tests/test_codeagent_workflow.py`; the second reports overlap with those removed paths.

- [ ] **Step 3: Apply the minimal manifest update**

In `config/pilot_readiness_gate.json`, keep all IDs and scoring fields unchanged. Replace the `plan_executor` title and evidence with:

```json
"title": "动态 Agent 任务链路",
"evidence_paths": [
  "app/services/codeagent_agent_runtime.py",
  "app/workers/codeagent_worker.py",
  "app/services/codeagent_verifier.py",
  "tests/test_codeagent_agent_runtime.py",
  "tests/test_codeagent_task_events.py"
]
```

Replace `deepresearch_retrieval.evidence_paths` with:

```json
"evidence_paths": [
  "app/services/deepresearch_retrieval.py",
  "app/services/codeagent_mcp_tools.py",
  "docs/codeagent-rag-retrieval.md",
  "tests/test_codeagent_external_rag.py",
  "tests/test_codeagent_mcp_service.py"
]
```

- [ ] **Step 4: Run the focused tests and verify the green state**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' tests/test_commercial_readiness_config.py tests/test_codeagent_rbac.py tests/test_model_governance.py tests/test_codeagent_runtime_cutover.py -q
```

Expected: all selected tests pass with exit code 0.

- [ ] **Step 5: Verify the original symptom and full regression suite**

Run:

```powershell
.\.venv\Scripts\python.exe -m app.cli.evaluate_readiness --gate --pretty
.\.venv\Scripts\python.exe -m pytest -q
git diff --check
```

Expected: readiness returns exit code 0 with `status: pilot_ready`; the full suite passes; `git diff --check` returns no output.

- [ ] **Step 6: Commit the repair**

```powershell
git add config/pilot_readiness_gate.json tests/test_commercial_readiness_config.py docs/superpowers/plans/2026-07-20-readiness-gate-runtime-evidence-repair.md
git commit -m "fix: align readiness gate with dynamic runtime"
```
