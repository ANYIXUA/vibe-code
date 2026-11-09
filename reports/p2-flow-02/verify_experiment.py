"""Independently check raw grades, paired counts, input identity and deltas."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from app.evals.agent_e2e_fixture import FixtureUnmatchedRecord
from app.evals.agent_e2e_grader import E2ETrace, grade_case
from app.evals.agent_e2e_schema import load_catalog


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    session = HERE / "arms/session-20261105"
    c = read(HERE / "comparison.json")
    lock = read(HERE / "lock/catalog.lock.json")
    catalog_path = ROOT / lock["locked_catalog"]["path"]
    catalog = load_catalog(catalog_path)
    cases = {case.id: case for case in catalog.cases}
    base = {x["id"]: x for x in read(ROOT / "reports/p2-flow-01/baseline/catalog.development.p2-gold-06-r1.json")["scenarios"]}
    for scenario in read(catalog_path)["scenarios"]:
        assert scenario == base[scenario["id"]], scenario["id"]
    assert set(cases) == set(base) - {"e2e-019", "e2e-020"}
    assert {"e2e-031", "e2e-032", "e2e-033"} <= set(cases)
    assert not {"e2e-008", "e2e-010", "e2e-029"} & set(cases)
    assert all(case.review_status == "pending_review" for case in catalog.cases)
    counts, independent = {}, {}
    for arm, key in (("A_control", "control"), ("B_improved", "improved")):
        directory = session / arm / "run"
        evaluation = read(directory / "evaluation.json")
        assert not evaluation["not_run"]
        assert [r["case_id"] for r in evaluation["completed_runs"]] == lock["case_set"]["case_ids"]
        assert evaluation["provenance"]["catalog_sha256"] == sha(catalog_path)
        counter = Counter()
        mismatch, missing, successful, protocol = 0, 0, 0, 0
        for record in evaluation["completed_runs"]:
            payload = read(directory / record["trace"])
            payload["fixture_unmatched_records"] = tuple(
                FixtureUnmatchedRecord(**item) for item in payload.get("fixture_unmatched_records", []))
            trace = E2ETrace(**payload)
            actual = json.loads(json.dumps(asdict(grade_case(cases[record["case_id"]], trace))))
            assert actual == record["grade"], record["case_id"]
            grade = record["grade"]
            counter["invalid_harness" if grade["invalid_harness"] else "pass" if grade["passed"] else "fail"] += 1
            mismatch += sum(r.mismatch_reason == "arguments_mismatch" for r in trace.fixture_unmatched_records)
            missing += sum(f.startswith("missing_required_tool:") for f in grade["failures"])
            successful += sum(o.get("status") in {"success", "succeeded"} for o in trace.observation_records)
            protocol += sum(e.get("event") == "model_output_rejected" for e in trace.event_records)
        summary = c["arms"][key]["summary"]
        assert {k: counter[k] for k in ("pass", "fail", "invalid_harness")} == summary["contract_verdicts"]
        assert mismatch == summary["tools"]["arguments_mismatch_calls"]
        assert missing == summary["tools"]["missing_required_tool_entries"]
        assert successful == summary["tools"]["successful_observations"]
        assert protocol == summary["protocol"]["model_output_rejected_events"]
        counts[arm] = len(evaluation["completed_runs"])
        independent[key] = dict(counter)
    assert len(c["paired"]) == len(cases) == 28
    assert c["delta"]["contract_pass"] == independent["improved"].get("pass", 0) - independent["control"].get("pass", 0)
    initial = read(session / "continuation.json")
    mismatches = [name for name, expected in initial["frozen_files_sha256"].items() if sha(ROOT / name) != expected]
    assert not mismatches, mismatches
    changed = subprocess.check_output(["git", "diff", "--name-only", "bea6ca2", "fe16052"], cwd=ROOT, text=True).splitlines()
    assert set(changed) == {"app/services/codeagent_mcp_tools.py", "tests/test_codeagent_argument_contract.py"}
    result = {"verified_at_utc": datetime.now(timezone.utc).isoformat(), "status": "passed",
              "catalog_projection_exact": True, "case_count": 28, "grades_recomputed": sum(counts.values()),
              "recorded_grades_equal": True, "independent_aggregate_counts": independent,
              "frozen_files_checked": len(initial["frozen_files_sha256"]), "frozen_file_mismatches": mismatches,
              "variant_changed_files": changed, "official_success_rate": "not_measured"}
    with (HERE / "verification.json").open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
