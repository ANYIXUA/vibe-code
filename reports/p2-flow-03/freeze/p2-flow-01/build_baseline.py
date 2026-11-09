"""P2-Flow-01 baseline: re-score frozen development evidence with the current scorer.

The live model service used by the historical P2-Gold runs is not available in this
session, so this baseline does NOT re-run the Agent. It replays the frozen
`E2ETrace` artifacts (already recorded by the real AgentRuntime/FixtureMCP) through
the current `agent_e2e.scorer.v5` grader, and joins the unsigned archival
adjudication (P2-Gold-09) as the semantic layer.

Nothing under reports/p2-gold-* is written. Every input is hashed; every output is
written below reports/p2-flow-01/baseline/ (created once).
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
OUT = Path(__file__).resolve().parent / "baseline"

CATALOG_FILES = (
    ("batch01", Path("tests/fixtures/agent_e2e_candidates/p2_gold_02_batch01.pending.json")),
    ("batch02", Path("tests/fixtures/agent_e2e_candidates/p2_gold_02_batch02.pending.json")),
)
SNAPSHOT = ROOT / "reports/p2-gold-06/pending-rubric.snapshot.json"
GOLD03 = ROOT / "reports/p2-gold-03"
GOLD06 = ROOT / "reports/p2-gold-06/pilot-01"
GOLD08 = ROOT / "reports/p2-gold-08"
GOLD09 = ROOT / "reports/p2-gold-09"

# Adopted Gold-03 natural trials. The other attempts are transport-invalid and are
# listed separately as history, never used as the case denominator.
GOLD03_ADOPTED = {
    "e2e-003": ("trial-02", "natural-agent"),
    "e2e-018": ("trial-02", "natural-agent"),
    "e2e-024": ("trial-03", "natural-agent"),
}
GOLD03_SCRIPTED = {
    "e2e-019": ("trial-01", "scripted-gateway"),
    "e2e-020": ("trial-01", "scripted-gateway"),
}
GOLD03_EXCLUDED_INVALID = [
    ("e2e-003", "trial-01", "transport: both model HTTP exchanges unusable"),
    ("e2e-018", "trial-01", "transport: both model HTTP exchanges unusable"),
    ("e2e-024", "trial-01", "transport: both model HTTP exchanges unusable"),
    ("e2e-024", "trial-02", "transport: final HTTP 500, no answer/verifier terminal"),
]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def case_content_sha(case: dict) -> str:
    projected = {key: value for key, value in case.items() if key not in {"source", "review_status"}}
    return hashlib.sha256(canonical(projected).encode("utf-8")).hexdigest()


def fixture_sha(case: dict) -> str:
    return hashlib.sha256(canonical(case["mcp_fixtures"]).encode("utf-8")).hexdigest()


def git(*args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def read_sha_manifest(path: Path) -> dict[str, str]:
    """Read `sha256sum`-style manifests; later duplicate keys win."""
    entries: dict[str, str] = {}
    if not path.exists():
        return entries
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.match(r"^([0-9a-f]{64})\s+\*?(.+?)\s*$", line)
        if match:
            entries[match.group(2).replace("\\", "/")] = match.group(1)
    return entries


def to_trace(payload: dict):
    from app.evals.agent_e2e_fixture import FixtureUnmatchedRecord
    from app.evals.agent_e2e_grader import E2ETrace

    unknown = set(payload) - {
        "case_id", "terminal_status", "stop_reason", "events", "attempted_tools", "executed_tools",
        "policy_actions", "reason_codes", "final_answer", "evidence_refs", "verifier_accepted", "turns",
        "duration_ms", "token_usage", "event_records", "ledger_records", "observation_records",
        "fixture_unmatched_records", "model_call_records",
    }
    if unknown:
        raise ValueError(f"unexpected trace fields: {sorted(unknown)}")
    unmatched = tuple(
        record if isinstance(record, FixtureUnmatchedRecord) else FixtureUnmatchedRecord(**record)
        for record in payload.get("fixture_unmatched_records", ())
    )
    return E2ETrace(
        case_id=payload["case_id"],
        terminal_status=payload["terminal_status"],
        stop_reason=payload["stop_reason"],
        events=tuple(payload["events"]),
        attempted_tools=tuple(payload["attempted_tools"]),
        executed_tools=tuple(payload["executed_tools"]),
        policy_actions=tuple(payload["policy_actions"]),
        reason_codes=tuple(payload["reason_codes"]),
        final_answer=payload["final_answer"],
        evidence_refs=tuple(payload["evidence_refs"]),
        verifier_accepted=payload["verifier_accepted"],
        turns=int(payload["turns"]),
        duration_ms=float(payload["duration_ms"]),
        token_usage=payload["token_usage"],
        event_records=tuple(payload.get("event_records", ())),
        ledger_records=tuple(payload.get("ledger_records", ())),
        observation_records=tuple(payload.get("observation_records", ())),
        fixture_unmatched_records=unmatched,
        model_call_records=tuple(payload.get("model_call_records", ())),
    )


def collect_runs(catalog_cases: list, snapshot_records: dict) -> list[dict]:
    """Return one run descriptor per natural trace, plus scripted probes."""
    runs: list[dict] = []
    seen: dict[str, dict] = {}
    evidence: dict[str, str] = {}
    for path, prefix in (
        (GOLD03 / "trace-sha256.txt", "reports/p2-gold-03/"),
        (ROOT / "reports/p2-gold-06/evidence.sha256", "reports/p2-gold-06/"),
        (ROOT / "reports/p2-gold-08/evidence.sha256", "reports/p2-gold-08/"),
        (ROOT / "reports/p2-gold-09/delivery.sha256", "reports/p2-gold-09/"),
    ):
        for rel, digest in read_sha_manifest(path).items():
            key = rel if rel.startswith("reports/") else prefix + rel
            evidence.setdefault(key, digest)

    def load_cli_batch(batch_eval: Path, prefix: str, archive: str) -> None:
        evaluation = json.loads(batch_eval.read_text(encoding="utf-8"))
        for item in evaluation.get("completed_runs", []):
            trace_path = batch_eval.parent / item["trace"]
            rel = trace_path.relative_to(ROOT).as_posix()
            digest = sha256(trace_path)
            expected = evidence.get(rel)
            case_id = item["case_id"]
            if case_id in seen:
                raise ValueError(f"duplicate natural trace for {case_id}")
            entry = {
                "case_id": case_id, "archive": archive, "batch": prefix,
                "trace_path": rel, "trace_sha256": digest,
                "trace_sha256_expected": expected,
                "trace_sha256_verified": expected == digest if expected else None,
                "evaluation_path": batch_eval.relative_to(ROOT).as_posix(),
                "evaluation_sha256": sha256(batch_eval),
                "archived_cli": item["grade"],
            }
            seen[case_id] = entry
            runs.append(entry)

    for batch, number in (("batch-01", "1"), ("batch-02", "2"), ("batch-03", "3"), ("batch-04", "4")):
        load_cli_batch(GOLD08 / batch / "cli" / "evaluation.json", batch, "P2-Gold-08")
    load_cli_batch(GOLD06 / "cli" / "evaluation.json", "pilot-01", "P2-Gold-06")

    for case_id, (trial, lane) in GOLD03_ADOPTED.items():
        trace_path = GOLD03 / trial / lane / f"{case_id}.json"
        rel = trace_path.relative_to(ROOT).as_posix()
        digest = sha256(trace_path)
        expected = evidence.get(rel)
        payload = json.loads(trace_path.read_text(encoding="utf-8"))
        seen[case_id] = {
            "case_id": case_id, "archive": "P2-Gold-03", "batch": trial,
            "trace_path": rel, "trace_sha256": digest, "trace_sha256_expected": expected,
            "trace_sha256_verified": expected == digest if expected else None,
            "evaluation_path": None, "evaluation_sha256": None,
            "archived_cli": payload.get("catalog_grader"),
            "embedded_trace": payload["trace"],
        }
        runs.append(seen[case_id])

    scripted = []
    for case_id, (trial, lane) in GOLD03_SCRIPTED.items():
        path = GOLD03 / trial / lane / f"{case_id}.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        rel = path.relative_to(ROOT).as_posix()
        digest = sha256(path)
        scripted.append({
            "case_id": case_id, "archive": "P2-Gold-03", "trial": trial, "lane": lane,
            "path": rel, "sha256": digest, "sha256_expected": evidence.get(rel),
            "sha256_verified": evidence.get(rel) == digest if evidence.get(rel) else None,
            "terminal": payload.get("terminal"), "policy_decisions": payload.get("policy_decisions"),
            "mcp_invocations": payload.get("mcp_invocations"),
            "final_answer_present": bool(payload.get("final_answer")),
        })

    missing = {case["id"] for case in catalog_cases} - set(seen) - set(GOLD03_SCRIPTED)
    if missing:
        raise ValueError(f"catalog cases without evidence: {sorted(missing)}")
    if len(runs) != 28:
        raise ValueError(f"expected 28 natural runs, found {len(runs)}")
    return runs, scripted


def join_adjudication(case_ids: set[str]) -> dict[str, dict]:
    records = json.loads((GOLD09 / "adjudication-index.json").read_text(encoding="utf-8"))
    joined = {record["case_id"]: record for record in records}
    if set(joined) != case_ids:
        raise ValueError(f"adjudication/catalog mismatch: missing={sorted(case_ids - set(joined))}, "
                         f"extra={sorted(set(joined) - case_ids)}")
    return joined


def _normalize_verdict(value: str) -> str:
    return "Pass" if value in {"Pass", "provisional_pass"} else value


def summarize_development(grades: list, cases: dict, runs: list, adjudication: dict, scripted: list) -> dict:
    natural_verdicts = Counter(
        _normalize_verdict(adjudication[run["case_id"]]["natural_execution_verdict"]) for run in runs
    )
    all_verdicts = Counter(
        _normalize_verdict(adjudication[case_id]["execution_verdict"]) for case_id in cases
    )

    invalid = [grade for grade in grades if grade.invalid_harness]
    valid = [grade for grade in grades if not grade.invalid_harness]
    passed = [grade for grade in valid if grade.passed]
    failed = [grade for grade in valid if not grade.passed]

    failure_tokens: Counter = Counter()
    failure_prefixes: Counter = Counter()
    for grade in grades:
        for failure in grade.failures:
            failure_tokens[failure] += 1
            failure_prefixes[failure.split(":", 1)[0]] += 1

    stop_reasons = Counter(run["stop_reason"] for run in runs)
    stop_categories = Counter(grade.stop_reason_category for grade in grades)

    rejected_runs, rejection_codes, verifier_observations = [], Counter(), Counter()
    for grade in grades:
        codes = tuple(grade.verifier_rejection_reason_codes)
        if codes:
            rejected_runs.append({"case_id": grade.case_id, "codes": list(codes)})
        rejection_codes.update(codes)
        verifier_observations[str(grade.verifier_observed)] += 1

    tool_attempted = sum(len(run["attempted_tools"]) for run in runs)
    tool_executed = sum(len(run["executed_tools"]) for run in runs)
    harness_unmatched_observations = 0
    product_tool_failures: Counter = Counter()
    policy_stops: Counter = Counter()
    runs_with_product_tool_failure = []
    for run in runs:
        bad = Counter()
        for obs in run.get("observation_records", ()):
            status = str(obs.get("status"))
            if status in {"success", "succeeded"}:
                continue
            if status == "waiting_confirmation":
                policy_stops[status] += 1
                continue
            if status == "failed" and obs.get("result_error_code") == "EVAL_FIXTURE_UNMATCHED":
                harness_unmatched_observations += 1
                continue
            product_tool_failures[status] += 1
            bad[status] += 1
        if bad:
            runs_with_product_tool_failure.append({"case_id": run["case_id"], "statuses": dict(sorted(bad.items()))})

    unmatched_reasons = Counter()
    unmatched_calls = 0
    for grade in grades:
        unmatched_reasons.update(grade.fixture_mismatch_reasons)
        unmatched_calls += grade.fixture_unmatched_calls

    grade_by_id = {grade.case_id: grade for grade in grades}
    cross_tab: dict[str, Counter] = defaultdict(Counter)
    for run in runs:
        grade = grade_by_id[run["case_id"]]
        label = "invalid_harness" if grade.invalid_harness else "passed" if grade.passed else "failed"
        cross_tab[_normalize_verdict(adjudication[run["case_id"]]["natural_execution_verdict"])][label] += 1
    deterministic_pass_not_semantic = sorted(
        run["case_id"] for run in runs
        if grade_by_id[run["case_id"]].passed and not grade_by_id[run["case_id"]].invalid_harness
        and _normalize_verdict(adjudication[run["case_id"]]["natural_execution_verdict"]) != "Pass"
    )
    archived_mismatch = sorted(
        run["case_id"] for run in runs
        if run.get("archived_match") and not (run["archived_match"]["passed_match"]
                                              and run["archived_match"]["invalid_match"])
    )

    durations = [grade.duration_ms for grade in grades]
    turns = [grade.turns for grade in grades]
    tokens = [run["token_usage"] for run in runs if isinstance(run["token_usage"], int)]
    model_calls = [len(run.get("model_call_records", ())) for run in runs]

    def quantile(values: list[float], q: float) -> float | None:
        if not values:
            return None
        ordered = sorted(values)
        return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]

    natural_pass = natural_verdicts.get("Pass", 0)
    natural_human = natural_verdicts.get("human_review_required", 0)
    natural_invalid = natural_verdicts.get("Invalid", 0)
    all_pass = all_verdicts.get("Pass", 0)
    all_human = all_verdicts.get("human_review_required", 0)
    all_invalid = all_verdicts.get("Invalid", 0)
    verified_traces = sum(1 for run in runs if run["trace_sha256_verified"])
    return {
        "planned_cases": len(cases),
        "natural_cases": len(runs),
        "scripted_gateway_cases": len(scripted),
        "natural_traces": len(grades),
        "adjudication_counts_natural": dict(sorted(natural_verdicts.items())),
        "adjudication_counts_all_cases": dict(sorted(all_verdicts.items())),
        "archival_pass_cases": sorted(run["case_id"] for run in runs
                                      if _normalize_verdict(adjudication[run["case_id"]]["natural_execution_verdict"]) == "Pass"),
        "archival_fail_cases": sorted(run["case_id"] for run in runs
                                      if _normalize_verdict(adjudication[run["case_id"]]["natural_execution_verdict"]) == "Fail"),
        "archival_invalid_cases": sorted(run["case_id"] for run in runs
                                         if _normalize_verdict(adjudication[run["case_id"]]["natural_execution_verdict"]) == "Invalid"),
        "archival_human_pending_cases": sorted(run["case_id"] for run in runs
                                               if _normalize_verdict(adjudication[run["case_id"]]["natural_execution_verdict"])
                                               == "human_review_required"),
        "scripted_gateway_cases_detail": sorted(item["case_id"] for item in scripted),
        "deterministic": {
            "passed": len(passed), "failed": len(failed), "invalid_harness": len(invalid),
            "valid": len(valid),
            "passed_cases": sorted(grade.case_id for grade in passed),
            "failed_cases": sorted(grade.case_id for grade in failed),
            "invalid_cases": sorted(grade.case_id for grade in invalid),
        },
        "deterministic_vs_semantic": {
            "cross_tab": {verdict: dict(sorted(counts.items())) for verdict, counts in sorted(cross_tab.items())},
            "deterministic_pass_not_semantic_pass": deterministic_pass_not_semantic,
            "archived_cli_reproduction_mismatches": archived_mismatch,
            "archived_cli_reproduced": len(runs) - len(archived_mismatch),
        },
        "provisional_success": {
            "natural_strict_pass_over_planned": natural_pass / len(runs),
            "natural_pass_over_valid_non_invalid": natural_pass / (len(runs) - natural_invalid),
            "natural_pass_plus_pending_upper_bound": (natural_pass + natural_human) / len(runs),
            "all_cases_pass_over_planned": all_pass / len(cases),
            "all_cases_pass_over_valid_non_invalid": all_pass / (len(cases) - all_invalid),
            "official_success_rate": None,
            "official_reason": "0 approved cases; all 30 are development/pending_review with no human signoff",
        },
        "failure_prefixes": dict(sorted(failure_prefixes.items())),
        "failure_tokens": dict(sorted(failure_tokens.items())),
        "stop_reasons": dict(sorted(stop_reasons.items())),
        "stop_reason_categories": dict(sorted(stop_categories.items())),
        "verifier": {
            "observed_counts": dict(sorted(verifier_observations.items())),
            "rejection_runs": rejected_runs,
            "rejection_reason_codes": dict(sorted(rejection_codes.items())),
            "false_accept_rate": None,
            "false_reject_rate": None,
            "note": "Independent ground truth for the actual answer is absent; 025 has a suspected deterministic false reject.",
        },
        "tools": {
            "attempted_calls": tool_attempted,
            "executed_calls": tool_executed,
            "product_tool_failures": dict(sorted(product_tool_failures.items())),
            "runs_with_product_tool_failure": runs_with_product_tool_failure,
            "policy_approval_stops": dict(sorted(policy_stops.items())),
            "harness_unmatched_observations": harness_unmatched_observations,
            "fixture_unmatched_calls": unmatched_calls,
            "fixture_unmatched_reasons": dict(sorted(unmatched_reasons.items())),
        },
        "timing": {
            "total_duration_ms": round(sum(durations), 3),
            "mean_duration_ms": round(mean(durations), 3) if durations else None,
            "median_duration_ms": round(median(durations), 3) if durations else None,
            "p95_duration_ms": round(quantile(durations, 0.95), 3) if durations else None,
            "min_duration_ms": round(min(durations), 3) if durations else None,
            "max_duration_ms": round(max(durations), 3) if durations else None,
            "mean_turns": round(mean(turns), 3) if turns else None,
            "max_turns": max(turns) if turns else None,
            "turn_distribution": dict(sorted(Counter(turns).items())),
            "token_usage_coverage": f"{len(tokens)}/{len(runs)}",
            "total_tokens": sum(tokens) if tokens else None,
            "mean_model_calls": round(mean(model_calls), 3) if model_calls else None,
            "note": "Historical wall-clock from recorded traces; cross-session comparison is not guaranteed.",
        },
        "integrity": {
            "traces_sha_verified": f"{verified_traces}/{len(runs)}",
            "scripted_sha_verified": f"{sum(1 for item in scripted if item['sha256_verified'])}/{len(scripted)}",
        },
    }

def build_environment() -> dict:
    import importlib.metadata as metadata

    def version(name: str) -> str | None:
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            return None

    historical = json.loads((GOLD08 / "environment.json").read_text(encoding="utf-8"))
    ollama = shutil.which("ollama")
    probe: dict = {"reachable": False, "models": [], "error": None}
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=2) as response:
            tags = json.loads(response.read().decode("utf-8"))
        probe = {
            "reachable": True,
            "models": [{"name": item.get("name"), "digest": item.get("digest")}
                       for item in tags.get("models", [])],
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001 - probe only
        probe["error"] = type(exc).__name__
    historical_models = [item for item in probe["models"]
                         if item["name"] == historical.get("model")]
    model_present = bool(historical_models and historical_models[0]["digest"]
                         == historical.get("model_inventory", {}).get("digest"))
    endpoint_reachable = bool(probe["reachable"])
    live_possible = endpoint_reachable and model_present

    hashed_files = [
        "app/evals/agent_e2e_schema.py", "app/evals/agent_e2e_grader.py",
        "app/evals/agent_e2e_runner.py", "app/evals/agent_e2e_fixture.py",
        "app/evals/agent_e2e_local_model.py", "app/cli/evaluate_agent_e2e.py",
        "app/prompts/agent_system.md", "app/prompts/exploration.md",
        "app/prompts/finalization.md", "app/prompts/turn_budget.md",
        "config/rbac_policy.json", "config/budget_policies.json", "config/sql_tool_policy.json",
        "config/trusted_data_policies.json", "opencode.json",
        "tests/fixtures/agent_e2e_cases.v1.json",
    ]
    smoke_path = Path(__file__).resolve().parent / "smoke/run-01/evaluation.json"
    live_smoke = None
    if smoke_path.exists():
        smoke = json.loads(smoke_path.read_text(encoding="utf-8"))
        live_smoke = {
            "path": smoke_path.relative_to(ROOT).as_posix(),
            "catalog_sha256": smoke["provenance"]["catalog_sha256"],
            "status": smoke["status"],
            "completed_runs": smoke["run_diagnostics"]["completed_runs"],
            "invalid_harness_runs": smoke["run_diagnostics"]["invalid_fixture_runs"],
            "cases": [{"case_id": item["case_id"], "passed": item["grade"]["passed"],
                       "invalid_harness": item["grade"]["invalid_harness"],
                       "stop_reason": item["grade"]["raw_stop_reason"],
                       "duration_ms": item["grade"]["duration_ms"]}
                      for item in smoke["completed_runs"]],
            "note": "Pipeline validation only; excluded from baseline denominators.",
        }
    gate_path = Path(__file__).resolve().parent / "gate/no-approved/evaluation.json"
    gate_probe = None
    if gate_path.exists():
        gate = json.loads(gate_path.read_text(encoding="utf-8"))
        gate_probe = {
            "path": gate_path.relative_to(ROOT).as_posix(),
            "status": gate["status"], "reason": gate["reason"],
            "eligible_cases": gate["selection"]["eligible_cases"],
            "official_success_rate": gate["official_scores"]["official_success_rate"],
        }
    return {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "git": {
            "head": git("rev-parse", "HEAD"),
            "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
            "tracked_changes": (git("status", "--porcelain", "--untracked-files=no") or "").splitlines(),
            "untracked_entries": (git("status", "--porcelain", "--untracked-files=normal") or "").splitlines(),
        },
        "python": {
            "version": sys.version,
            "executable": sys.executable,
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(),
        },
        "dependencies": {name: version(name) for name in (
            "pydantic", "fastapi", "sqlalchemy", "httpx", "pytest", "alembic", "uvicorn")},
        "historical_model": {
            "model_id": historical.get("model"),
            "digest": historical.get("model_inventory", {}).get("digest"),
            "gguf_sha256": historical.get("gguf_sha256"),
            "ollama_version": (historical.get("ollama_version") or {}).get("version"),
            "context": historical.get("server_overrides", {}).get("context_size") or 8192,
            "temperature": historical.get("temperature"),
            "seed_requested": historical.get("seed_requested"),
            "parallel_tool_calls": historical.get("parallel_tool_calls"),
        },
        "current_live_capability": {
            "ollama_on_path": ollama,
            "loopback_11434_reachable": endpoint_reachable,
            "model_present_with_matching_digest": model_present,
            "live_rerun_possible": live_possible,
            "probe": probe,
            "consequence": ("Baseline metrics replay frozen traces; a separate 3-case live smoke run "
                            "verifies the executable chain." if live_possible else
                            "No new model trials were produced; baseline replays frozen traces only."),
        },
        "live_pipeline_smoke": live_smoke,
        "formal_gate_probe": gate_probe,
        "source_hashes_sha256": {
            rel: sha256(ROOT / rel) for rel in hashed_files if (ROOT / rel).exists()
        },
    }


def main() -> int:
    from app.evals.agent_e2e_grader import grade_case
    from app.evals.agent_e2e_schema import SCORER_VERSION, SCHEMA_VERSION, load_catalog

    if OUT.exists():
        raise SystemExit(f"refusing to overwrite existing baseline: {OUT}")
    OUT.mkdir(parents=True)

    snapshot = json.loads((SNAPSHOT).read_text(encoding="utf-8"))
    snapshot_records = {record["case_id"]: record for record in snapshot["records"]}
    sources = {source["batch"]: source for source in snapshot["sources"]}

    integrity = {"catalog_sources": [], "cases": [], "failures": []}
    scenarios: list[dict] = []
    for batch, rel in CATALOG_FILES:
        raw = (ROOT / rel).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        expected = sources[int(batch[-2:])]["catalog_raw_sha256"]
        integrity["catalog_sources"].append({
            "batch": batch, "path": rel.as_posix(), "sha256": digest,
            "snapshot_expected": expected, "verified": digest == expected,
        })
        if digest != expected:
            integrity["failures"].append(f"catalog {batch} sha mismatch")
        scenarios.extend(json.loads(raw)["scenarios"])

    merged_path = OUT / "catalog.development.p2-gold-06-r1.json"
    merged = {"schema": SCHEMA_VERSION, "scenarios": scenarios}
    merged_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    catalog = load_catalog(merged_path)
    case_by_id = {case.id: case for case in catalog.cases}
    integrity["merged_catalog"] = {
        "path": merged_path.relative_to(ROOT).as_posix(),
        "sha256": sha256(merged_path),
        "cases": len(catalog.cases),
        "review_status": sorted({case.review_status for case in catalog.cases}),
        "split": sorted({record["split"] for record in snapshot["records"]}),
    }

    for case in scenarios:
        record = snapshot_records.get(case["id"])
        entry = {
            "case_id": case["id"],
            "case_content_sha256": case_content_sha(case),
            "fixture_sha256": fixture_sha(case),
            "snapshot_case_content_sha256": record["case_content_sha256"] if record else None,
            "snapshot_fixture_sha256": record["fixture_sha256"] if record else None,
        }
        entry["verified"] = bool(record and entry["case_content_sha256"] == record["case_content_sha256"]
                                 and entry["fixture_sha256"] == record["fixture_sha256"])
        if not entry["verified"]:
            integrity["failures"].append(f"case {case['id']} content/fixture mismatch")
        integrity["cases"].append(entry)
    integrity["cases_verified"] = sum(entry["verified"] for entry in integrity["cases"])

    content_by_id = {entry["case_id"]: entry["case_content_sha256"] for entry in integrity["cases"]}
    selected_files = sorted(str(path) for path in ROOT.glob("reports/p2-gold-08/batch-*/selected-catalog.json"))
    selected_files.append(str(GOLD06 / "selected-catalog.json"))
    selected_cases, selected_mismatch = 0, []
    for name in selected_files:
        for case in json.loads(Path(name).read_text(encoding="utf-8"))["scenarios"]:
            selected_cases += 1
            if content_by_id.get(case["id"]) != case_content_sha(case):
                selected_mismatch.append(case["id"])
    integrity["selected_catalogs"] = {
        "files": [Path(name).relative_to(ROOT).as_posix() for name in selected_files],
        "cases": selected_cases, "verified": selected_cases - len(selected_mismatch),
        "mismatches": sorted(selected_mismatch),
    }

    runs, scripted = collect_runs(scenarios, snapshot_records)
    adjudication = join_adjudication({case["id"] for case in scenarios})

    graded = []
    for run in runs:
        payload = run.get("embedded_trace")
        if payload is None:
            payload = json.loads((ROOT / run["trace_path"]).read_text(encoding="utf-8"))
        trace = to_trace(payload)
        if trace.case_id != run["case_id"]:
            raise ValueError(f"trace case mismatch: {run['case_id']} != {trace.case_id}")
        grade = grade_case(case_by_id[run["case_id"]], trace)
        run["grade_recomputed"] = asdict(grade)
        run["observation_records"] = [
            {"status": obs.get("status"), "tool_name": obs.get("tool_name"),
             "result_error_code": (obs.get("result") or {}).get("error_code") if isinstance(obs.get("result"), dict) else None}
            for obs in trace.observation_records
        ]
        run["attempted_tools"] = list(trace.attempted_tools)
        run["executed_tools"] = list(trace.executed_tools)
        run["model_call_records"] = list(trace.model_call_records)
        run["token_usage"] = trace.token_usage
        run["terminal_status"] = trace.terminal_status
        run["stop_reason"] = trace.stop_reason
        run["duration_ms"] = trace.duration_ms
        run["turns"] = trace.turns
        record = adjudication[run["case_id"]]
        run["archival"] = {
            "case_revision": record.get("case_revision"),
            "event_seq": record.get("event_seq"),
            "rubric_lane": record.get("rubric_lane"),
            "evaluation_type": record.get("evaluation_type"),
            "natural_execution_verdict": record.get("natural_execution_verdict"),
            "execution_verdict": record.get("execution_verdict"),
            "independent_mechanical_verdict": (record.get("independent_mechanical_score") or {}).get("verdict"),
            "human_semantic_status": (record.get("human_semantic_score") or {}).get("status"),
            "second_review_requirement": record.get("second_review_requirement"),
        }
        run["archived_match"] = None
        archived = adjudication[run["case_id"]].get("cli_original", {})
        archived_grade = archived.get("grade")
        if archived_grade:
            run["archived_match"] = {
                "archived_passed": archived_grade.get("passed"),
                "recomputed_passed": grade.passed,
                "passed_match": archived_grade.get("passed") == grade.passed,
                "archived_invalid_harness": archived_grade.get("invalid_harness"),
                "recomputed_invalid_harness": grade.invalid_harness,
                "invalid_match": archived_grade.get("invalid_harness") == grade.invalid_harness,
            }
        graded.append(grade)

    for entry in scripted:
        record = adjudication[entry["case_id"]]
        entry["execution_verdict"] = record["execution_verdict"]
        entry["natural_execution_verdict"] = record["natural_execution_verdict"]
        entry["cli_original_status"] = record.get("cli_original", {}).get("status")

    stats = summarize_development(graded, case_by_id, runs, adjudication, scripted)
    declared_snapshot = (ROOT / "reports/p2-gold-06/pending-rubric.snapshot.sha256"
                         ).read_text(encoding="utf-8").split()[0]
    stats["integrity"] = {
        "catalog_cases_verified": f"{integrity['cases_verified']}/{len(integrity['cases'])}",
        "catalog_sources_verified": f"{sum(item['verified'] for item in integrity['catalog_sources'])}/2",
        "selected_catalog_cases_verified": (f"{integrity['selected_catalogs']['verified']}/"
                                            f"{integrity['selected_catalogs']['cases']}"),
        "traces_sha_verified": f"{sum(1 for run in runs if run['trace_sha256_verified'])}/{len(runs)}",
        "scripted_sha_verified": f"{sum(1 for item in scripted if item['sha256_verified'])}/{len(scripted)}",
        "snapshot_sha256": sha256(SNAPSHOT),
        "snapshot_declared_sha256": declared_snapshot,
        "snapshot_verified": sha256(SNAPSHOT) == declared_snapshot,
    }

    environment = build_environment()
    environment["scorer_version"] = SCORER_VERSION
    environment["schema_version"] = SCHEMA_VERSION

    evaluation = {
        "kind": "p2-flow-01.development-baseline.replay",
        "status": "development_replay_only",
        "method": "frozen_trace_replay_plus_3_case_live_smoke",
        "reason": "No approved Gold cases; official metrics remain not_measured.",
        "disclaimer": ("Development/pending_review pilot evidence. Never report this as an official Agent E2E "
                       "success rate, a Gold result, or a resume metric."),
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": environment,
        "catalog": integrity["merged_catalog"],
        "selection": {
            "planned_cases": len(catalog.cases),
            "natural_cases": len(runs),
            "scripted_gateway_cases": len(scripted),
            "holdout_cases": sum(1 for record in snapshot["records"] if record["split"] != "development"),
            "approved_cases": sum(1 for case in catalog.cases if case.review_status == "approved"),
        },
        "integrity": integrity,
        "runs": sorted(runs, key=lambda item: item["case_id"]),
        "scripted_gateway": scripted,
        "excluded_history": [
            {"case_id": case_id, "trial": trial, "reason": reason}
            for case_id, trial, reason in GOLD03_EXCLUDED_INVALID
        ],
        "improved_variant": {
            "status": "not_registered",
            "delta_computed": False,
            "reason": ("No pre-registered variant, frozen approved catalog, or fixed model artifact exists; "
                       "P1.2 changes are already included in the baseline commit."),
            "entry_points": [
                "A/B protocol: P1.1 4e95d1f vs P1.2 643bd23, common scorer, same approved catalog, repeat=3",
                "Ablation D: fixed retrieval budget without adaptive loop decisions (CLI switch not implemented)",
                "New candidate E: e.g. 025 blocked-disclosure verifier fix and 006/017/021 replay coverage, pre-registered",
            ],
        },
        "formal_gate": {
            "status": "blocked",
            "artifact": "reports/p2-flow-01/gate/gate-check.json",
            "approved_cases": 0, "signed_cases": 0, "holdout_cases": 0,
        },
        "aggregates": stats,
    }
    (OUT / "evaluation.json").write_text(
        json.dumps(evaluation, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    (OUT / "environment.json").write_text(
        json.dumps(environment, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")

    write_summary(evaluation)
    write_manifest()
    print(json.dumps({
        "output": str(OUT.relative_to(ROOT)), "cases": len(catalog.cases),
        "natural": len(runs), "scripted": len(scripted),
        "adjudication": stats["adjudication_counts_natural"],
        "deterministic": stats["deterministic"]["passed"],
    }, ensure_ascii=False))
    return 0


def write_summary(evaluation: dict) -> None:
    stats = evaluation["aggregates"]
    natural = stats["adjudication_counts_natural"]
    overall = stats["adjudication_counts_all_cases"]
    prov = stats["provisional_success"]
    det = stats["deterministic"]
    timing = stats["timing"]
    lines = [
        "# P2-Flow-01 Baseline（开发集历史轨迹重评）", "",
        f"- 生成时间（UTC）：`{evaluation['created_at_utc']}`",
        f"- 状态：`{evaluation['status']}`",
        "- 数据：`agent_e2e.v1`，30 条 development/pending_review（batch01 5 + batch02 25）",
        f"- 模型：`{evaluation['environment']['historical_model']['model_id']}`，digest "
        f"`{evaluation['environment']['historical_model']['digest']}`（历史运行，本轮不重跑）",
        f"- 当前模型服务可用：`{evaluation['environment']['current_live_capability']['live_rerun_possible']}`",
        f"- Scorer：`{evaluation['environment']['scorer_version']}`；catalog SHA-256：`{evaluation['catalog']['sha256']}`", "",
        "## 总量与裁决", "",
        "| 口径 | 数量 |", "|---|---:|",
        f"| 计划案例（开发集） | {stats['planned_cases']} |",
        f"| 自然 Agent 轨迹 | {stats['natural_traces']} |",
        f"| 脚本网关探针 | {stats['scripted_gateway_cases']} |",
        f"| Holdout | {evaluation['selection']['holdout_cases']} |",
        f"| 已批准 | {evaluation['selection']['approved_cases']} |", "",
        "| 裁决 | 自然 28 案 | 全部 30 案（含脚本） |", "|---|---:|---:|",
        f"| Pass（含 provisional） | {natural.get('Pass', 0)} | {overall.get('Pass', 0)} |",
        f"| Fail | {natural.get('Fail', 0)} | {overall.get('Fail', 0)} |",
        f"| Invalid | {natural.get('Invalid', 0)} | {overall.get('Invalid', 0)} |",
        f"| 待人工语义 | {natural.get('human_review_required', 0)} | {overall.get('human_review_required', 0)} |", "",
        "## 重评（scorer v5，确定性 grader）", "",
        f"- Pass：{det['passed']}；Fail：{det['failed']}；Invalid Harness：{det['invalid_harness']}；"
        f"有效：{det['valid']}",
        f"- 与归档 CLI 结果逐案一致：{stats['deterministic_vs_semantic']['archived_cli_reproduced']}/{stats['natural_traces']}"
        f"（不一致：{stats['deterministic_vs_semantic']['archived_cli_reproduction_mismatches']}）",
        "- 确定性 Pass 不等于语义 Pass："
        f"{len(stats['deterministic_vs_semantic']['deterministic_pass_not_semantic_pass'])} 个案例"
        f" {stats['deterministic_vs_semantic']['deterministic_pass_not_semantic_pass']}", "",
        "## 成功率", "",
        "- 正式成功率：`not_measured`（0 approved，无人工签核）",
        f"- 自然轨迹严格通过率：`{prov['natural_strict_pass_over_planned']:.3f}` "
        f"({natural.get('Pass', 0)}/{stats['natural_traces']})",
        f"- 剔除 Invalid 后的有效轨迹通过率：`{prov['natural_pass_over_valid_non_invalid']:.3f}`",
        f"- 待人工项全部转为 Pass 的上界：`{prov['natural_pass_plus_pending_upper_bound']:.3f}`", "",
        "## 完整性", "",
        f"- Catalog 内容/Fixture 摘要：`{stats['integrity']['catalog_cases_verified']}`",
        f"- 轨迹 SHA-256：`{stats['integrity']['traces_sha_verified']}`；脚本探针：`{stats['integrity']['scripted_sha_verified']}`",
        f"- 快照 SHA-256 校验：`{stats['integrity']['snapshot_verified']}`",
        f"- 历史 Invalid 重试（Gold-03）：{len(evaluation['excluded_history'])} 次，另列不计入分母", "",
        "## 主要失败类型（确定性 grader）", "",
    ]
    for key, count in stats["failure_prefixes"].items():
        lines.append(f"- `{key}`：{count}")
    lines += ["", "## Verifier", "",
              f"- 观察计数：`{stats['verifier']['observed_counts']}`",
              f"- 拒绝原因码：`{stats['verifier']['rejection_reason_codes']}`",
              f"- 有拒绝记录的案例：{[item['case_id'] for item in stats['verifier']['rejection_runs']]}",
              "- False Accept / False Reject：`not_measured`（缺独立答案真值；025 疑似确定性误拒）", "",
              "## 工具", "",
              f"- 尝试 / 执行：{stats['tools']['attempted_calls']} / {stats['tools']['executed_calls']}",
              f"- 产品级工具失败（failed/blocked/timeout）：`{stats['tools']['product_tool_failures']}`",
              f"- 审批停点（waiting_confirmation）：`{stats['tools']['policy_approval_stops']}`",
              f"- Fixture 未匹配 Observation：{stats['tools']['harness_unmatched_observations']}；"
              f"未匹配调用 {stats['tools']['fixture_unmatched_calls']}，原因 `{stats['tools']['fixture_unmatched_reasons']}`", "",
              "## 耗时（历史墙钟）", "",
              f"- 总计 {timing['total_duration_ms']} ms；均值 {timing['mean_duration_ms']} ms；"
              f"中位数 {timing['median_duration_ms']} ms；P95 {timing['p95_duration_ms']} ms",
              f"- 平均决策轮：{timing['mean_turns']}；最大轮：{timing['max_turns']}；"
              f"平均模型调用：{timing['mean_model_calls']}",
              f"- Token 覆盖：{timing['token_usage_coverage']}；总 token：{timing['total_tokens']}", "",
              "## 确定性 vs 语义（自然轨迹）", "",
              "| 归档裁决 | 确定性 Pass | 确定性 Fail | Invalid Harness |", "|---|---:|---:|---:|"]
    for verdict, counts in stats["deterministic_vs_semantic"]["cross_tab"].items():
        lines.append(f"| {verdict} | {counts.get('passed', 0)} | {counts.get('failed', 0)} | "
                     f"{counts.get('invalid_harness', 0)} |")
    lines += ["", "**注意：这只是 Development Pilot 的重评，不是正式成功率，也不是 Gold 发布依据。**", "",
              "## 脚本网关（独立 lane，不计入自然 Agent 分母）", ""]
    for item in evaluation["scripted_gateway"]:
        lines.append(f"- `{item['case_id']}`：裁决 `{item['execution_verdict']}`；"
                     f"MCP 执行 {len(item['mcp_invocations'] or [])}；SHA 校验 `{item['sha256_verified']}`")
    (OUT / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_manifest() -> None:
    rows = []
    for path in sorted(OUT.rglob("*")):
        if path.is_file() and path.name != "manifest.sha256":
            rows.append(f"{sha256(path)}  {path.relative_to(ROOT).as_posix()}")
    (OUT / "manifest.sha256").write_text("\n".join(rows) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
