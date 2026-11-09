"""Continue only unstarted Development cases after an interrupted process.

The original Runtime, fixture, prompt, verifier, scorer, timeout and HTTP
transport are imported from the frozen experiment. The ledger is append-only.
"""
from collections import defaultdict
import argparse
import json
import os
import sys
import time

from inspect_history import HERE, V4, TOOLS, load_catalog, read, rows, save, file_hash
from run_scale06 import (
    CASE_TIMEOUT, REQUEST_TIMEOUT, frozen_files, load_rules, model_config, prior, run_case, validate,
)

RUN = HERE / "dev-run-001-bailian"
PREFLIGHT = HERE / "online-preflight-v1"
STARTS = RUN / "resume-starts"
FATAL = prior.FATAL_CODES | {"eval_cost_cap", "eval_network_guard", "declared_fixture_contract_error",
                            "no_pinned_model_evidence"}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def reconcile(unknown_usage_reserve=0):
    registration = read(RUN / "registration.json")
    planned = registration["planned_case_ids"]
    scores = [row for _, row in rows(RUN / "scores")]
    require([r["case_id"] for r in scores] == planned[:len(scores)], "scores_are_not_a_contiguous_prefix")
    http = [row for _, row in rows(RUN / "http")]
    by_case = defaultdict(list)
    known_cost = 0.0
    compact = []
    order = {cid: i for i, cid in enumerate(planned)}
    previous = -1
    for i, record in enumerate(http, 1):
        require(record["exchange"] == i and record["endpoint"] == prior.ENDPOINT
                and record["request"]["model"] == prior.MODEL, "exchange_identity_mismatch")
        case_index = order[record["case_id"]]
        require(case_index >= previous, "exchange_case_order_mismatch")
        previous = case_index
        by_case[record["case_id"]].append(i)
        raw = record.get("response") or {}
        usage = prior.known_usage(raw, "chat")
        require(usage is not None or unknown_usage_reserve > 0, "unmeasured_historical_exchange")
        known_cost += prior.estimate_cost(*usage) if usage else unknown_usage_reserve
        compact.append({k: record.get(k) for k in (
            "case_id", "exchange", "logical_call", "attempt", "status", "request_id", "failure", "latency_ms",
            "returned_model", "response_version_fields",
        )} | {"usage": usage, "has_tool_calls": any(choice.get("message", {}).get("tool_calls")
                                                  for choice in raw.get("choices", []))})
    require(all(r["http_exchanges"] == by_case[r["case_id"]] for r in scores), "score_exchange_binding_mismatch")
    require(all((RUN / "traces" / f"{i:03}.json").is_file() or r.get("invalid_reason") == "harness_interrupted"
                for i, r in enumerate(scores, 1)), "score_trace_binding_mismatch")
    markers = {r["case_id"] for _, r in rows(STARTS)}
    following = {cid for cid in by_case.keys() | markers if order[cid] >= len(scores)}
    require(not following or following == {planned[len(scores)]}, "noncontiguous_interruption")
    interrupted = next(iter(following), None)
    return registration, scores, compact, by_case, known_cost, interrupted


def charge_interruptions(scores):
    return sum(r.get("uncertain_request_reserve_cny", 0) for r in scores)


def recover(task_token_budget, plan):
    registration, scores, http, by_case, known_cost, interrupted = plan
    if interrupted is None:
        return
    index = len(scores) + 1
    # Serial transport may have lost at most one exchange at process exit.
    # Reserve the entire effective case token budget as input plus max output.
    reserve = prior.estimate_cost(task_token_budget, prior.MAX_OUTPUT)
    trace = RUN / "traces" / f"{index:03}.json"
    require(not trace.exists(), "unpaired_runtime_trace_requires_reconciliation")
    save(RUN / "scores" / f"{index:03}.json", {
        "case_id": interrupted, "outcome": "Invalid", "invalid_reason": "harness_interrupted",
        "stop_reason": "harness_interrupted", "terminal_status": None, "duration_ms": None,
        "http_exchanges": by_case[interrupted], "fixture_mismatch_reasons": [],
        "verifier_rejection_reason_codes": [], "uncertain_request_reserve_cny": reserve,
        "recovery": "partial evidence only, no recovered terminal trace or contract grade",
    })


def run():
    require(not (RUN / "summary.json").exists(), "development_already_finalized")
    require((HERE / "online.lock").is_file(), "original_interruption_marker_missing")
    static = validate()
    require(static == read(HERE / "static-preflight.json"), "preflight_drift")
    config = read(RUN / "model-config.json")
    freeze = read(RUN / "execution-lock.json")
    require(frozen_files() == freeze == read(PREFLIGHT / "execution-lock.json"), "execution_lock_drift")
    require(config == read(PREFLIGHT / "model-config.json") and read(PREFLIGHT / "summary.json")["status"] == "passed",
            "preflight_configuration_drift")
    key, source, cap, project_limit = prior.credentials()
    settings = prior.isolated_settings(key).model_copy(update={
        "model_timeout_seconds": REQUEST_TIMEOUT,
        "codeagent_agent_model_timeout_seconds": REQUEST_TIMEOUT,
        "codeagent_agent_deadline_seconds": CASE_TIMEOUT,
    })
    require(model_config(settings, source, cap, project_limit, freeze) == config, "model_configuration_drift")
    unknown_usage_reserve = prior.estimate_cost(settings.model_task_token_budget, prior.MAX_OUTPUT)
    plan = reconcile(unknown_usage_reserve)
    recover(settings.model_task_token_budget, plan)
    registration, scores, records, _, known_cost, interrupted = reconcile(unknown_usage_reserve)
    require(interrupted is None, "reconciliation_incomplete")
    budget_used = registration["budget_already_reserved_cny"]
    guard_used = known_cost + charge_interruptions(scores)
    require(guard_used + budget_used < cap, "remaining_budget_unavailable")
    cases = load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases
    rules = load_rules()
    require([case.id for case in cases] == registration["planned_case_ids"], "development_scope_changed")
    interrupted_cases = [row["case_id"] for row in scores if row["invalid_reason"] == "harness_interrupted"]
    recovery_id = len(list(RUN.glob("recovery-*.json"))) + 1
    save(RUN / f"recovery-{recovery_id:02}.json", {
        "started_at_utc": prior.now(), "completed_rows_before_resume": len(scores), "preserved_exchanges": len(records),
        "interrupted_cases": interrupted_cases, "resume_from_ordinal": len(scores) + 1,
        "known_prior_development_cost_cny": known_cost, "unknown_request_reserve_cny": charge_interruptions(scores),
        "preflight_guard_cny": budget_used, "config_freeze_digest": config["freeze_digest"],
        "recovery_coordinator_sha256": file_hash(HERE / "resume_scale06.py"), "pid": os.getpid(),
    })
    print(f"recovery from {len(scores) + 1}/160; guard {guard_used + budget_used:.6f}", flush=True)
    stop = None
    with prior.ModelOnlyNetwork() as network:
        gateway = prior.RecordedGateway(settings, RUN, network, cap - budget_used)
        gateway.records = records
        gateway.logical_call = records[-1]["logical_call"] if records else 0
        gateway.charged_estimate = guard_used
        for index, case in enumerate(cases[len(scores):], len(scores) + 1):
            save(STARTS / f"{index:03}.json", {"case_id": case.id, "started_at_utc": prior.now()})
            try:
                row, _ = run_case(case, rules[case.id], gateway, RUN, index)
            except Exception as exc:
                save(RUN / f"recovery-error-{index:03}.json", gateway.clean({
                    "case_id": case.id, "error_type": type(exc).__name__, "message": str(exc),
                }))
                raise
            scores.append(row)
            print(f"development {index}/160 {case.id} {row['outcome']} {row['stop_reason']} "
                  f"total_guard={budget_used + gateway.charged_estimate:.5f}", flush=True)
            if row["invalid_reason"] in FATAL:
                stop = row["invalid_reason"]
                break
            time.sleep(.5)
    if frozen_files() != freeze:
        stop = stop or "configuration_drift"
    _, scores, _, _, _, pending = reconcile(unknown_usage_reserve)
    require(pending is None, "unfinished_case_during_finalization")
    metrics = prior.diagnostics([r for r in scores if r["invalid_reason"] != "harness_interrupted"], gateway.records)
    metrics["total_run"] = len(scores)
    metrics["Invalid"] += len(interrupted_cases)
    if interrupted_cases:
        metrics["invalid_reasons"]["harness_interrupted"] = len(interrupted_cases)
    result = {
        "status": "completed_with_interruption" if stop is None and len(scores) == len(cases) else "stopped",
        "stop": stop, "finished_at_utc": prior.now(), "planned": len(cases),
        "not_run": registration["planned_case_ids"][len(scores):], "interrupted_cases": interrupted_cases,
        "budget_guard_consumed_cny": gateway.charged_estimate,
        "budget_guard_cumulative_cny": gateway.charged_estimate + budget_used, "metrics": metrics,
    }
    save(RUN / "summary.json", result)
    return 0 if not result["not_run"] and stop is None else 2


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--check", action="store_true")
    args = cli.parse_args()
    if args.check:
        _, scores, http, _, cost, interrupted = reconcile()
        print(json.dumps({"completed_rows": len(scores), "http": len(http), "known_cost_cny": cost,
                          "interrupted_case": interrupted, "freeze_verified": frozen_files() == read(RUN / "execution-lock.json")}))
    else:
        guard = HERE / "resume.lock"
        save(guard, {"pid": os.getpid(), "started_at_utc": prior.now()})
        try:
            sys.exit(run())
        finally:
            guard.unlink()

