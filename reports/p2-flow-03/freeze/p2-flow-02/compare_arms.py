"""P2-Flow-02: paired comparison of the two live arms.

Reads only recorded artifacts (evaluation.json + traces + environment.json) and
writes one machine-readable comparison. No metric is invented: everything is
derived from grader output or from the trace the grader scored.

    python compare_arms.py
"""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SESSION = HERE / "arms" / "session-20261105"
A_DIR = SESSION / "A_control" / "run"
B_DIR = SESSION / "B_improved" / "run"
A_ENV = SESSION / "A_control" / "environment.json"
B_ENV = SESSION / "B_improved" / "environment.json"
BASELINE = ROOT / "reports" / "p2-flow-01" / "baseline" / "evaluation.json"
LOCK = HERE / "lock" / "catalog.lock.json"
OUT = HERE / "comparison.json"

PROTOCOL_FAMILY = {
    "model_protocol_correction_exhausted",
    "invalid_model_output",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def verdict(grade: dict) -> str:
    if grade.get("invalid_harness"):
        return "INVALID"
    if grade.get("passed"):
        return "PASS"
    return "FAIL"


def load_arm(run_dir: Path) -> dict:
    evaluation = json.loads((run_dir / "evaluation.json").read_text(encoding="utf-8"))
    runs: dict[str, dict] = {}
    for record in evaluation["completed_runs"]:
        trace = json.loads((run_dir / record["trace"]).read_text(encoding="utf-8"))
        if record["case_id"] in runs:
            raise ValueError("duplicate case; cannot collapse repetitions")
        assert trace["case_id"] == record["case_id"]
        runs[record["case_id"]] = {
            "trace_relative_path": record["trace"],
            "repetition": record["repetition"],
            "grade": record["grade"],
            "trace": trace,
        }
    return {"evaluation": evaluation, "runs": runs, "run_dir": run_dir}


def arm_summary(arm: dict) -> dict:
    runs = arm["runs"]
    verdicts = Counter(verdict(item["grade"]) for item in runs.values())
    durations = [float(item["trace"]["duration_ms"]) for item in runs.values()]
    turns = [int(item["trace"]["turns"]) for item in runs.values()]
    unmatched = [record for item in runs.values()
                 for record in (item["trace"].get("fixture_unmatched_records") or [])]
    unmatched_reasons = Counter(record["mismatch_reason"] for record in unmatched)
    attempted = sum(len(item["trace"].get("attempted_tools") or []) for item in runs.values())
    executed = sum(len(item["trace"].get("executed_tools") or []) for item in runs.values())
    verifier_codes = Counter(code for item in runs.values()
                             for code in (item["grade"].get("verifier_rejection_reason_codes") or []))
    runs_with_rejection = sum(bool(item["grade"].get("verifier_rejection_reason_codes"))
                              for item in runs.values())
    protocol_rejections = 0
    for item in runs.values():
        protocol_rejections += sum(1 for event in (item["trace"].get("event_records") or [])
                                   if event.get("event") == "model_output_rejected")
    missing_required = sum(1 for item in runs.values()
                           for failure in (item["grade"].get("failures") or [])
                           if str(failure).startswith("missing_required_tool:"))
    observations = [obs for item in runs.values()
                    for obs in item["trace"].get("observation_records", [])]
    observation_statuses = Counter(str(obs.get("status")) for obs in observations)
    product_failures = Counter(str(obs.get("status")) for obs in observations
                               if obs.get("status") in {"failed", "blocked"}
                               and (obs.get("result") or {}).get("error_code") != "EVAL_FIXTURE_UNMATCHED")
    tokens = [item["trace"].get("token_usage") for item in runs.values()]
    token_total = sum(int(value) for value in tokens if isinstance(value, int))
    token_covered = sum(isinstance(value, int) for value in tokens)
    return {
        "cases": len(runs),
        "not_run": len(arm["evaluation"].get("not_run") or []),
        "contract_verdicts": {"pass": verdicts["PASS"], "fail": verdicts["FAIL"],
                              "invalid_harness": verdicts["INVALID"]},
        "status": arm["evaluation"].get("status"),
        "tools": {
            "attempted": attempted,
            "executed": executed,
            "matched": executed - len(unmatched),
            "fixture_unmatched_calls": len(unmatched),
            "fixture_unmatched_reasons": dict(sorted(unmatched_reasons.items())),
            "arguments_mismatch_calls": unmatched_reasons.get("arguments_mismatch", 0),
            "missing_required_tool_entries": missing_required,
            "successful_observations": sum(obs.get("status") in {"success", "succeeded"} for obs in observations),
            "observation_statuses": dict(sorted(observation_statuses.items())),
            "matched_product_failures": dict(sorted(product_failures.items())),
        },
        "verifier": {
            "runs_with_rejection": runs_with_rejection,
            "rejection_codes_total": sum(verifier_codes.values()),
            "rejection_codes": dict(sorted(verifier_codes.items())),
            "observed_counts": dict(sorted(Counter(
                str(item["grade"].get("verifier_observed")) for item in runs.values()).items())),
        },
        "protocol": {
            "model_output_rejected_events": protocol_rejections,
            "runs_with_rejected_output": sum(any(e.get("event") == "model_output_rejected"
                for e in item["trace"].get("event_records", [])) for item in runs.values()),
            "runs_with_protocol_stop": sum(
                1 for item in runs.values()
                if item["trace"].get("stop_reason") in PROTOCOL_FAMILY),
            "stop_reasons": dict(sorted(Counter(
                str(item["trace"].get("stop_reason")) for item in runs.values()).items())),
        },
        "latency_ms": {
            "total": sum(durations) if durations else None,
            "mean": sum(durations) / len(durations) if durations else None,
            "median": percentile(durations, 0.5),
            "p95": percentile(durations, 0.95),
            "min": min(durations) if durations else None,
            "max": max(durations) if durations else None,
        },
        "turns": {"mean": sum(turns) / len(turns) if turns else None,
                  "max": max(turns) if turns else None},
        "tokens": {"total": token_total, "covered_cases": token_covered},
        "four_way_conservative": {
            "pass": 0, "fail": verdicts["FAIL"], "invalid": verdicts["INVALID"],
            "human_review_required": verdicts["PASS"],
            "rule": "No fresh semantic adjudication. Contract PASS goes to pending human review, not semantic PASS. Invalid is grader diagnostic; model/harness attribution is separate.",
        },
    }


def main() -> int:
    if OUT.exists():
        raise SystemExit(f"refusing to overwrite {OUT}")
    arm_a = load_arm(A_DIR)
    arm_b = load_arm(B_DIR)
    env_a = json.loads(A_ENV.read_text(encoding="utf-8"))
    env_b = json.loads(B_ENV.read_text(encoding="utf-8"))
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    frozen = json.loads(BASELINE.read_text(encoding="utf-8"))
    frozen_by_id = {item["case_id"]: item for item in frozen["runs"]}

    summary_a = arm_summary(arm_a)
    summary_b = arm_summary(arm_b)
    expected_ids = lock["case_set"]["case_ids"]

    cases = sorted(set(arm_a["runs"]) | set(arm_b["runs"]))
    paired = []
    for case_id in cases:
        a = arm_a["runs"].get(case_id)
        b = arm_b["runs"].get(case_id)
        frozen_item = frozen_by_id.get(case_id, {})
        a_verdict = verdict(a["grade"]) if a else "NOT_RUN"
        b_verdict = verdict(b["grade"]) if b else "NOT_RUN"
        if a_verdict == "PASS" and b_verdict != "PASS":
            change = "degraded"
        elif a_verdict != "PASS" and b_verdict == "PASS":
            change = "improved"
        elif a_verdict == b_verdict:
            change = "unchanged"
        else:
            change = "changed_within_non_pass"
        a_unmatched = len(a["trace"].get("fixture_unmatched_records") or []) if a else None
        b_unmatched = len(b["trace"].get("fixture_unmatched_records") or []) if b else None
        paired.append({
            "case_id": case_id,
            "category": (a or b)["grade"].get("category"),
            "frozen_baseline_contract": (verdict(frozen_item["grade_recomputed"])
                                         if frozen_item else None),
            "frozen_baseline_semantic": (frozen_item.get("archival") or {}).get(
                "natural_execution_verdict"),
            "control": {
                "trace_path": str((A_DIR / a["trace_relative_path"]).relative_to(ROOT)) if a else None,
                "verdict": a_verdict,
                "stop_reason": a["trace"].get("stop_reason") if a else None,
                "failures": a["grade"].get("failures") if a else None,
                "unmatched_calls": a_unmatched,
                "duration_ms": a["trace"].get("duration_ms") if a else None,
                "verifier_codes": a["grade"].get("verifier_rejection_reason_codes") if a else None,
                "tools_attempted": list(a["trace"].get("attempted_tools", [])) if a else [],
                "tools_executed": list(a["trace"].get("executed_tools", [])) if a else [],
                "successful_observations": sum(o.get("status") in {"success", "succeeded"}
                    for o in a["trace"].get("observation_records", [])) if a else 0,
                "protocol_errors": sum(e.get("event") == "model_output_rejected"
                    for e in a["trace"].get("event_records", [])) if a else 0,
            },
            "improved": {
                "trace_path": str((B_DIR / b["trace_relative_path"]).relative_to(ROOT)) if b else None,
                "verdict": b_verdict,
                "stop_reason": b["trace"].get("stop_reason") if b else None,
                "failures": b["grade"].get("failures") if b else None,
                "unmatched_calls": b_unmatched,
                "duration_ms": b["trace"].get("duration_ms") if b else None,
                "verifier_codes": b["grade"].get("verifier_rejection_reason_codes") if b else None,
                "tools_attempted": list(b["trace"].get("attempted_tools", [])) if b else [],
                "tools_executed": list(b["trace"].get("executed_tools", [])) if b else [],
                "successful_observations": sum(o.get("status") in {"success", "succeeded"}
                    for o in b["trace"].get("observation_records", [])) if b else 0,
                "protocol_errors": sum(e.get("event") == "model_output_rejected"
                    for e in b["trace"].get("event_records", [])) if b else 0,
            },
            "change": change,
            "tool_change": ("unmatched_reduced" if a_unmatched is not None and b_unmatched is not None
                            and b_unmatched < a_unmatched else
                            "unmatched_increased" if a_unmatched is not None and b_unmatched is not None
                            and b_unmatched > a_unmatched else "same"),
        })

    improvements = [row["case_id"] for row in paired if row["change"] == "improved"]
    degradations = [row["case_id"] for row in paired if row["change"] == "degraded"]
    unchanged = [row["case_id"] for row in paired if row["change"] == "unchanged"]
    changed_non_pass = [row["case_id"] for row in paired if row["change"] == "changed_within_non_pass"]
    tool_reduced = [row["case_id"] for row in paired if row["tool_change"] == "unmatched_reduced"]
    tool_increased = [row["case_id"] for row in paired if row["tool_change"] == "unmatched_increased"]

    frozen_verdicts = Counter(verdict(item["grade_recomputed"]) for item in frozen["runs"])
    frozen_summary = {"status": frozen.get("status"),
                      "contract_verdicts": {"pass": frozen_verdicts["PASS"],
                                            "fail": frozen_verdicts["FAIL"],
                                            "invalid_harness": frozen_verdicts["INVALID"]},
                      "semantic_verdicts": dict(sorted(Counter(
                          (item.get("archival") or {}).get("natural_execution_verdict")
                          for item in frozen["runs"]).items()))}

    def delta(key_path: list[str]) -> int | float | None:
        left = summary_a
        right = summary_b
        for key in key_path:
            left = left.get(key) if isinstance(left, dict) else None
            right = right.get(key) if isinstance(right, dict) else None
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return right - left
        return None

    guardrails = {
        "G1_degraded_passes": {"observed": len(degradations), "limit": 1,
                               "ok": len(degradations) <= 1, "cases": degradations},
        "G2_invalid_count": {"control": summary_a["contract_verdicts"]["invalid_harness"],
                             "improved": summary_b["contract_verdicts"]["invalid_harness"],
                             "ok": summary_b["contract_verdicts"]["invalid_harness"]
                             <= summary_a["contract_verdicts"]["invalid_harness"]},
        "G3_not_run": {"control": summary_a["not_run"], "improved": summary_b["not_run"],
                       "ok": summary_a["not_run"] == 0 and summary_b["not_run"] == 0
                       and list(arm_a["runs"]) == list(arm_b["runs"]) == expected_ids},
        "G4_frozen_inputs": {
            "catalog_sha_equal": env_a["catalog"]["sha256"] == env_b["catalog"]["sha256"]
                == lock["locked_catalog"]["sha256"] == sha256(ROOT / lock["locked_catalog"]["path"]),
            "catalog_sha": env_a["catalog"]["sha256"],
            "scorer_equal": env_a["dataset"]["scorer_version"] == env_b["dataset"]["scorer_version"],
            "scorer": env_a["dataset"]["scorer_version"],
            "model_tags_equal": env_a["model_service"]["tags"] == env_b["model_service"]["tags"],
            "model_tags": env_a["model_service"]["tags"],
            "graded_inputs_equal": all(
                env_a["source_sha256"][name] == env_b["source_sha256"][name]
                for name in ("app/evals/agent_e2e_grader.py", "app/evals/agent_e2e_schema.py",
                             "app/evals/agent_e2e_runner.py", "app/evals/agent_e2e_fixture.py",
                             "app/evals/agent_e2e_local_model.py", "app/services/model_gateway.py",
                             "app/prompts/agent_system.md")),
            "treatment_inputs_changed": [
                name for name in env_a["source_sha256"]
                if env_a["source_sha256"][name] != env_b["source_sha256"][name]],
            "all_other_source_equal": all(env_a["source_sha256"][name] == env_b["source_sha256"][name]
                for name in env_a["source_sha256"] if name != "app/services/codeagent_mcp_tools.py"),
            "python_equal": env_a["python"] == env_b["python"],
            "inference_equal": env_a["inference"] == env_b["inference"],
            "clean_pinned_commits": (env_a["git"]["head"] == "bea6ca229129652f139e30c14a86dc6943f59261"
                and env_b["git"]["head"] == "fe1605256c728f7d613af332755a78be0dbf7a73"
                and not env_a["git"]["working_tree_dirty"] and not env_b["git"]["working_tree_dirty"]),
        },
    }
    guardrails["G4_frozen_inputs"]["ok"] = bool(
        guardrails["G4_frozen_inputs"]["catalog_sha_equal"]
        and guardrails["G4_frozen_inputs"]["scorer_equal"]
        and guardrails["G4_frozen_inputs"]["model_tags_equal"]
        and guardrails["G4_frozen_inputs"]["graded_inputs_equal"]
        and guardrails["G4_frozen_inputs"]["all_other_source_equal"]
        and guardrails["G4_frozen_inputs"]["python_equal"]
        and guardrails["G4_frozen_inputs"]["inference_equal"]
        and guardrails["G4_frozen_inputs"]["clean_pinned_commits"])

    for arm_name, before in (("A_control", env_a), ("B_improved", env_b)):
        after = json.loads((SESSION / arm_name / "environment.after.json").read_text(encoding="utf-8"))
        stable = all(before[key] == after[key] for key in ("python", "dataset", "catalog", "source_sha256", "tool_contract", "model_service", "inference"))
        stable = stable and before["git"]["head"] == after["git"]["head"] and not after["git"]["working_tree_dirty"]
        guardrails["G4_frozen_inputs"][arm_name + "_stable"] = stable
        guardrails["G4_frozen_inputs"]["ok"] &= stable
    integrity = json.loads((SESSION / "integrity.after.json").read_text(encoding="utf-8"))
    guardrails["G4_frozen_inputs"]["preserved_files"] = integrity
    guardrails["G4_frozen_inputs"]["ok"] &= not integrity["mismatches"]

    metrics = {
        "M1_arguments_mismatch": {"control": summary_a["tools"]["arguments_mismatch_calls"],
                                  "improved": summary_b["tools"]["arguments_mismatch_calls"],
                                  "target": "<= 2", "met": summary_b["tools"]["arguments_mismatch_calls"] <= 2},
        "M2_missing_required_tool": {"control": summary_a["tools"]["missing_required_tool_entries"],
                                     "improved": summary_b["tools"]["missing_required_tool_entries"],
                                     "target": "<= 4", "met": summary_b["tools"]["missing_required_tool_entries"] <= 4},
        "M3_contract_pass": {"control": summary_a["contract_verdicts"]["pass"],
                             "improved": summary_b["contract_verdicts"]["pass"],
                             "target": ">= 20", "met": summary_b["contract_verdicts"]["pass"] >= 20},
        "M4_matched_execution_rate": {
            "control": summary_a["tools"]["matched"] / summary_a["tools"]["attempted"] if summary_a["tools"]["attempted"] else None,
            "improved": summary_b["tools"]["matched"] / summary_b["tools"]["attempted"] if summary_b["tools"]["attempted"] else None,
            "target": "increase"},
        "M5_protocol_errors": {"control": summary_a["protocol"]["model_output_rejected_events"],
                               "improved": summary_b["protocol"]["model_output_rejected_events"],
                               "target": "no increase",
                               "met": summary_b["protocol"]["model_output_rejected_events"]
                               <= summary_a["protocol"]["model_output_rejected_events"]},
        "M6_verifier_rejections": {"control": summary_a["verifier"]["rejection_codes_total"],
                                   "improved": summary_b["verifier"]["rejection_codes_total"],
                                   "target": "no increase",
                                   "met": summary_b["verifier"]["rejection_codes_total"]
                                   <= summary_a["verifier"]["rejection_codes_total"]},
        "M7_latency": {
            "control_mean_ms": summary_a["latency_ms"]["mean"],
            "improved_mean_ms": summary_b["latency_ms"]["mean"],
            "control_p95_ms": summary_a["latency_ms"]["p95"],
            "improved_p95_ms": summary_b["latency_ms"]["p95"],
            "mean_ratio": (summary_b["latency_ms"]["mean"] / summary_a["latency_ms"]["mean"])
            if summary_a["latency_ms"]["mean"] else None,
            "p95_ratio": (summary_b["latency_ms"]["p95"] / summary_a["latency_ms"]["p95"])
            if summary_a["latency_ms"]["p95"] else None,
            "target": "no material regression (>20%)"},
    }
    metrics["M4_matched_execution_rate"]["met"] = (
        metrics["M4_matched_execution_rate"]["control"] is not None
        and metrics["M4_matched_execution_rate"]["improved"] is not None
        and metrics["M4_matched_execution_rate"]["improved"] > metrics["M4_matched_execution_rate"]["control"])
    metrics["M7_latency"]["met"] = all(
        metrics["M7_latency"][key] is not None and metrics["M7_latency"][key] <= 1.2
        for key in ("mean_ratio", "p95_ratio"))

    guardrails_ok = all(item["ok"] for item in guardrails.values())
    if not (guardrails["G4_frozen_inputs"]["ok"] and guardrails["G3_not_run"]["ok"]):
        decision = "not_comparable"
    elif metrics["M1_arguments_mismatch"]["met"] and metrics["M2_missing_required_tool"]["met"] and guardrails_ok:
        decision = "improved"
    elif metrics["M1_arguments_mismatch"]["met"] and guardrails_ok:
        decision = "partial"
    else:
        decision = "negative"

    comparison = {
        "kind": "p2-flow-02.paired-comparison",
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "decision": decision,
        "decision_rule": "see preregistration.json; semantic layer not re-adjudicated",
        "inputs": {
            "preregistration": "reports/p2-flow-02/preregistration.json",
            "catalog_lock": "reports/p2-flow-02/lock/catalog.lock.json",
            "catalog_sha256": lock["locked_catalog"]["sha256"],
            "control_evaluation": str((A_DIR / "evaluation.json").relative_to(ROOT)),
            "improved_evaluation": str((B_DIR / "evaluation.json").relative_to(ROOT)),
            "control_environment": str(A_ENV.relative_to(ROOT)),
            "improved_environment": str(B_ENV.relative_to(ROOT)),
            "frozen_baseline": "reports/p2-flow-01/baseline/evaluation.json",
            "frozen_baseline_summary": frozen_summary,
        },
        "arms": {
            "control": {"env": env_a["git"], "summary": summary_a},
            "improved": {"env": env_b["git"], "summary": summary_b},
        },
        "delta": {
            "contract_pass": delta(["contract_verdicts", "pass"]),
            "contract_fail": delta(["contract_verdicts", "fail"]),
            "invalid_harness": delta(["contract_verdicts", "invalid_harness"]),
            "attempted_tools": delta(["tools", "attempted"]),
            "executed_tools": delta(["tools", "executed"]),
            "matched_calls": delta(["tools", "matched"]),
            "fixture_unmatched_calls": delta(["tools", "fixture_unmatched_calls"]),
            "arguments_mismatch_calls": delta(["tools", "arguments_mismatch_calls"]),
            "missing_required_tool_entries": delta(["tools", "missing_required_tool_entries"]),
            "verifier_rejection_codes": delta(["verifier", "rejection_codes_total"]),
            "protocol_rejected_events": delta(["protocol", "model_output_rejected_events"]),
            "mean_duration_ms": delta(["latency_ms", "mean"]),
            "p95_duration_ms": delta(["latency_ms", "p95"]),
            "successful_observations": delta(["tools", "successful_observations"]),
        },
        "metrics": metrics,
        "guardrails": guardrails,
        "case_changes": {
            "improved": improvements,
            "degraded": degradations,
            "unchanged": unchanged,
            "changed_within_non_pass": changed_non_pass,
            "tool_unmatched_reduced": tool_reduced,
            "tool_unmatched_increased": tool_increased,
        },
        "paired": paired,
        "semantic_delta": {"status": "not_comparable", "delta": None,
            "reason": "Archived semantic verdicts were not applied to new answers. Fresh semantic adjudication is outstanding; contract passes remain human_review_required."},
        "denominator_note": "28 is the paired case count, never a success-rate denominator. No success rate is computed. Contract PASS is a separate deterministic diagnostic; pending semantic review and invalid runs are listed separately.",
        "official_metrics": "not_measured (0 approved cases; pending_review development data only)",
        "artifact_sha256": {
            "A/evaluation.json": sha256(A_DIR / "evaluation.json"),
            "B/evaluation.json": sha256(B_DIR / "evaluation.json"),
            "A/environment.json": sha256(A_ENV),
            "B/environment.json": sha256(B_ENV),
        },
    }
    OUT.write_text(json.dumps(comparison, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "decision": decision,
        "A": summary_a["contract_verdicts"], "B": summary_b["contract_verdicts"],
        "M1": metrics["M1_arguments_mismatch"], "M2": metrics["M2_missing_required_tool"],
        "improved": improvements, "degraded": degradations,
        "out": str(OUT.relative_to(ROOT)),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
