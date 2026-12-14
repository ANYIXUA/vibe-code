"""Validate the frozen extended scenarios against the phase2 harness itself.

For every case: (1) parse with the harness's own EvalCase model; (2) replay the
offline script against FixtureTools; (3) run the harness TaskVerifier on the
scripted final answer (with tools.restarted simulated for checkpoint cases,
as the runtime loop would set it). A case is design-valid iff the verifier
accepts its own scripted answer.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path("/home/hatch/workspace/vibe-code")
HARNESS = Path("/home/hatch/workspace/eval-phase2")
HERE = Path(__file__).parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HARNESS))

from codeagent_loop_eval import EvalCase, EvalProfile, FixtureTools, TaskVerifier  # noqa: E402


def main() -> int:
    suite = json.loads((HERE / "scenarios_extended.json").read_text(encoding="utf-8"))
    profiles = [EvalProfile.model_validate(p) for p in suite["profiles"]]
    assert [p.name for p in profiles] == ["tight", "balanced", "roomy"]
    results = []
    ok = True
    for raw in suite["cases"]:
        case = EvalCase.model_validate(raw)
        tools = FixtureTools(case)
        answer = None
        for step in case.script:
            if "tool" in step:
                tools(step["tool"], step["arguments"])
            else:
                answer = step["answer"]
        if case.recovery == "checkpoint":
            tools.restarted = True  # set by the runtime loop in a real run
        verdict = TaskVerifier(tools).evaluate(None, answer or "")
        accepted = bool(verdict.accepted) if hasattr(verdict, "accepted") else bool(verdict[1])
        reasons = list(verdict.reason_codes) if hasattr(verdict, "reason_codes") else list(verdict[2])
        entry = {"case_id": case.id, "category": case.category, "recovery": case.recovery,
                 "script_steps": len(case.script), "verifier_accepted": accepted,
                 "verifier_reasons": reasons,
                 "tool_call_statuses": [(c["tool"], c["status"]) for c in tools.calls]}
        results.append(entry)
        print(f"{case.id:26s} accepted={accepted} reasons={reasons}")
        ok = ok and accepted
    (HERE / "validation_extended.json").write_text(
        json.dumps({"all_accepted": ok, "cases": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("ALL ACCEPTED" if ok else "SOME REJECTED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
