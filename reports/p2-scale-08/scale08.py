"""Frozen Scale-08 Development orchestration and contract classification."""
import argparse
import ast
from collections import Counter
from dataclasses import asdict
from importlib.metadata import version
import inspect
import json
import os
from pathlib import Path
import platform
import sqlite3
import ssl
import textwrap
import traceback
import subprocess
import sys
import time
import certifi

HERE = Path(__file__).resolve().parent
SCALE07 = HERE.parent / "p2-scale-07"
sys.path.insert(0, str(SCALE07))
from transport import CASE_TIMEOUT, REQUEST_TIMEOUT, ROOT, UNKNOWN_MARGIN_CNY, Gateway, checkpoint, prior
from contract import Scale06Fixture, load_rules
from preflight import ANCHORS, validate
from protocol import R4, TOOLS, V3, V4, digest, file_hash, load_catalog, read, score
from app.evals.agent_e2e_archive import restore_trace
from app import prompts
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_entity_memory import EntityMemoryService

FREEZE = HERE / "freeze"
ONLINE = HERE / "online"
PHASE = HERE / "offline"
RUNS = ("run-01", "run-02")
N = 160
INTER_CASE_DELAY = .5
PROTOCOL = (SCALE07 / "freeze/freeze-protocol.md").read_text(encoding="utf-8").replace(
    "P2-Scale-07 冻结协议 v1", "P2-Scale-08 冻结协议 v1",
) + "\n评分入口从磁盘加载轨迹并恢复嵌套诊断对象。所有有效时限见新清单及离线传播验证。\n"
CONFIG = {
    "model": prior.MODEL, "provider": "DashScope / Bailian", "region": "cn-beijing", "endpoint": prior.ENDPOINT,
    "temperature": 0.0, "enable_thinking": False, "stream": False, "seed": "seed_unset",
    "tool_choice": "auto only with tools", "parallel_tool_calls": False, "max_tokens": prior.MAX_OUTPUT,
    "request_wall_timeout_seconds": REQUEST_TIMEOUT, "case_wall_budget_seconds": CASE_TIMEOUT,
    "http_retries": 0, "concurrency": 1, "inter_case_delay_seconds": INTER_CASE_DELAY,
}
PERSISTED_TRANSPORT_TIMEOUTS = {"request_timeout", "case_timeout"}
FATAL = prior.FATAL_CODES | {
    "model_rate_limited", "model_unavailable", "model_transport_error", "model_not_configured",
    "eval_cost_cap", "eval_network_guard", "declared_fixture_contract_error",
    "no_pinned_model_evidence", "invalid_provider_response", "runner_exception",
    "model_task_token_budget_exceeded", "model_task_cost_budget_exceeded",
}


def require(condition, code):
    if not condition:
        raise ValueError(code)


def git(*arguments):
    return subprocess.check_output(["git", *arguments], cwd=ROOT, encoding="utf-8", errors="replace").strip()


def cases_and_rules():
    cases = load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases
    rules = load_rules()
    ids = [case.id for case in cases]
    require(len(ids) == len(set(ids)) == N and set(ids) == set(rules)
            and all(case.id.startswith("dev-") and case.review_status == "pending_review" for case in cases),
            "development_scope_changed")
    return cases, rules


def score_raw(case, rule, raw, http_records):
    trace = restore_trace(raw["trace"])
    grade = score(case, rule, trace, harness_fault=bool(raw["fixture_contract_faults"]))
    errors = [row["error_code"] for row in trace.model_call_records if row.get("error_code")]
    pinned = [r for r in http_records if r.get("status") == 200 and r["response_complete"]
              and not r.get("failure") and r.get("returned_model") == prior.MODEL
              and r.get("request_id") and r.get("known_usage") is not None]
    bad_identity = any(r.get("status") == 200 and r["response_complete"] and r.get("returned_model") != prior.MODEL
                       for r in http_records)
    incomplete_provider_output = any(r.get("failure") == "invalid_response" for r in http_records)
    invalid = next((e for e in errors if e in FATAL and e != "model_transport_error"), None)
    if invalid is None:
        if grade.invalid_harness:
            invalid = "declared_fixture_contract_error"
        elif incomplete_provider_output:
            invalid = "invalid_provider_response"
        elif bad_identity:
            invalid = "no_pinned_model_evidence"
        elif trace.stop_reason in {"model_transport_error", "model_timeout", "model_deadline_exceeded", "deadline_exceeded"}:
            transport = http_records[-1].get("failure") if http_records else None
            if transport in PERSISTED_TRANSPORT_TIMEOUTS:
                invalid = transport
            elif trace.stop_reason == "model_timeout":
                invalid = "request_timeout"
            elif trace.stop_reason == "deadline_exceeded":
                invalid = "agent_loop_deadline"
            elif trace.stop_reason == "model_deadline_exceeded":
                invalid = "model_admission_deadline"
            else:
                invalid = trace.stop_reason
        elif trace.stop_reason in FATAL:
            invalid = trace.stop_reason
        elif not pinned:
            invalid = "no_pinned_model_evidence"

    return {
        "case_id": case.id, "outcome": "Invalid" if invalid else "Pass" if grade.passed else "Fail",
        "invalid_reason": invalid, "duration_ms": trace.duration_ms, "grade": asdict(grade),
        "fixture_mismatch_reasons": list(grade.fixture_mismatch_reasons),
        "verifier_rejection_reason_codes": list(grade.verifier_rejection_reason_codes),
        "attempted": len(trace.attempted_tools), "executed": len(trace.executed_tools),
        "matched": len(raw["matched_fixtures"]), "terminal_status": trace.terminal_status,
        "stop_reason": trace.stop_reason, "verifier_accepted": trace.verifier_accepted,
        "http_exchanges": [r["exchange"] for r in http_records], "http_evidence_ok": bool(pinned),
        "gateway_actions": list(trace.policy_actions),
    }


def run_case(case, rule, gateway, output, index):
    gateway.case_id = case.id
    gateway.case_deadline = time.monotonic() + CASE_TIMEOUT
    start = len(gateway.records)
    case_file = f"{index:03}.json"
    checkpoint(output / "case-starts" / case_file, {
        "case_id": case.id, "index": index, "started_at_utc": prior.now(), "first_expected_exchange": start + 1,
    })
    journal_index = 0
    def event_sink(record):
        nonlocal journal_index
        journal_index += 1
        checkpoint(output / "events" / f"{index:03}" / f"{journal_index:05}.json", gateway.clean(record))

    fixture = Scale06Fixture(case, rule)
    trace = prior.run_case(case, gateway, settings=gateway.settings, fixture=fixture, event_sink=event_sink)
    raw = {"trace": asdict(trace), "matched_fixtures": fixture.matches, "fixture_contract_faults": fixture.harness_faults}
    # Publish terminal evidence before calling the scorer.
    trace_path = output / "traces" / case_file
    checkpoint(trace_path, gateway.clean(raw))
    raw = read(trace_path)
    row = score_raw(case, rule, raw, gateway.records[start:])
    checkpoint(output / "scores" / case_file, gateway.clean(row))
    return row, raw


def package_versions():
    return {name: version(name) for name in ("httpx", "httpcore", "anyio", "certifi", "pydantic",
                                            "pydantic-settings", "SQLAlchemy", "langgraph", "mcp", "jsonschema")}


def effective_settings(key):
    # The historical isolation helper strips Settings environment overrides. Restore
    # the caller environment so subsequent credential checks see the same inputs.
    saved = dict(os.environ)
    try:
        settings = prior.isolated_settings(key)
    finally:
        os.environ.update(saved)
    return settings.model_copy(update={
        "model_timeout_seconds": REQUEST_TIMEOUT, "codeagent_agent_model_timeout_seconds": REQUEST_TIMEOUT,
        "codeagent_agent_deadline_seconds": CASE_TIMEOUT, "model_max_retries": 0,
    })


def effective_config(settings, cases):
    runtimes = [AgentRuntime(gateway=None, settings=settings, max_turns=case.expected.max_turns,
                            total_timeout_seconds=float(settings.codeagent_agent_deadline_seconds)) for case in cases]
    stages = ast.parse(textwrap.dedent(inspect.getsource(EntityMemoryService.prepare)))
    entity_limit, = [ast.literal_eval(keyword.value) for node in ast.walk(stages)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                     and node.func.id == "model_call_context" for keyword in node.keywords
                     if keyword.arg == "deadline_seconds"]
    with sqlite3.connect(":memory:") as connection:
        busy_timeout_ms = connection.execute("PRAGMA busy_timeout").fetchone()[0]
    connection.close()
    return {
        "request": {"gateway_active_seconds": settings.active_model_timeout_seconds,
                    "transport_wall_cap_seconds": REQUEST_TIMEOUT, "httpx_phase_timeouts": None,
                    "connect_tls_write_read_cap": "shared earliest monotonic deadline",
                    "http_retries": settings.active_model_max_retries},
        "stage": {"agent_decision_model_seconds": runtimes[0].model_timeout_seconds,
                  "entity_extraction_seconds": entity_limit, "entity_max_output_tokens": 512,
                  "fixture_mcp_seconds": None, "verifier_wall_timeout_seconds": None,
                  "sqlite_busy_timeout_ms": busy_timeout_ms,
                  "confirmation_token_ttl_seconds": settings.codeagent_confirmation_ttl_seconds,
                  "confirmation_wait_blocks_runner": False},
        "case": {"agent_runtime_seconds": runtimes[0].total_timeout_seconds,
                 "outer_http_admission_seconds": CASE_TIMEOUT,
                 "fixture_verifier_scoring_separate_deadlines": None,
                 "case_deadline_preemption": "cooperative Runtime checks and bounded HTTP; no hard thread kill"},
        "process": {"hard_wall_timeout_seconds": None, "external_watchdog_seconds": None,
                    "inter_case_delay_seconds": INTER_CASE_DELAY, "workers": 1,
                    "retry_backoff_seconds": None},
        "inactive_paths": ["Redis and Worker", "MCP subprocess and sandbox", "readonly SQL and RAG",
                           "human confirmation resume", "external semantic judge", "fallback model"],
        "deadline_propagation": "min(outer case, remaining Runtime, stage, gateway, transport); no retry",
        "agent_elapsed_check": "starts before entity extraction; includes it in the 40s post-call check; "
                               "decision transport scope starts later and is independently clamped",
        "model": {"provider": settings.model_provider, "model": settings.active_model_chat_model,
                  "base_url": settings.active_model_base_url, "temperature": settings.active_model_temperature,
                  "max_output_tokens": settings.model_max_output_tokens,
                  "fallback_enabled": settings.model_fallback_enabled,
                  "task_token_budget": settings.model_task_token_budget, "task_cost_budget": settings.model_task_cost_budget},
        "runtime": {"case_turn_limits": {case.id: runtime.max_turns for case, runtime in zip(cases, runtimes)},
                    "soft_turns": settings.codeagent_agent_soft_turns,
                    "turn_extension": settings.codeagent_agent_turn_extension,
                    "no_progress_turns": settings.codeagent_agent_no_progress_turns,
                    "context_budget_tokens": settings.codeagent_agent_context_budget_tokens,
                    "max_observation_bytes": settings.codeagent_max_observation_bytes},
        "environment": {"executable": sys.executable, "platform": platform.platform(),
                        "sqlite": sqlite3.sqlite_version, "tls": ssl.OPENSSL_VERSION,
                        "ca_bundle_sha256": file_hash(Path(certifi.where()))},
    }


def frozen_inputs():
    # Development paths only. The parent V3 manifest is metadata and its Holdout paths are never resolved.
    paths = {
        *ANCHORS, R4, ROOT / "opencode.json", ROOT / "requirements.txt", ROOT / "requirements-dev.txt",
        *(ROOT / "app").rglob("*.py"),
        *(p for p in (ROOT / "app/prompts").rglob("*") if p.is_file() and "__pycache__" not in p.parts),
        *(p for p in (ROOT / "config").rglob("*") if p.is_file() and "__pycache__" not in p.parts),
        *(V3 / "development").rglob("*.json"), *(V4 / name for name in ("catalog.pending.json", "protocol.json", "summary.json")),
        HERE.parent / "p2-scale-01/batches/dev-s01-batch01.pending.json",
        *(HERE.parent / "p2-scale-04" / name for name in ("protocol.py", "run_bailian.py")),
        HERE.parent / "p2-scale-05/run_online.py",
        *(HERE.parent / "p2-scale-06" / name for name in ("contract.py", "inspect_history.py", "preflight.py")),
        *(SCALE07 / name for name in ("analysis.py", "transport.py", "freeze/freeze-protocol.md")),
        *(HERE.glob("*.py")),
        *(PHASE / name for name in ("acceptance.json", "pricing.json", "fixture-preflight.json",
            "historical-roundtrips.json", "nested-timeout-probe.json", "protected-history-sha256.json",
            "original-traceback.log", "regression-red.log", "core-pytest-verified.log")),
    }
    return {p.relative_to(ROOT).as_posix(): file_hash(p) for p in sorted(paths)}


def summaries(directory, entries):
    with (directory / "SHA256SUMS").open("x", encoding="utf-8", newline="\n") as output:
        output.writelines(f"{value}  {name}\n" for name, value in sorted(entries.items()))


def check_acceptance(acceptance):
    require(acceptance.get("status") == "accepted" and acceptance.get("model_api_requests") == 0,
            "offline_acceptance_missing")
    require(set(acceptance["checks"]) == {"original_failure_reproduced", "original_archive_scored",
            "historical_roundtrip", "runtime_roundtrip", "verifier_regression", "fixture_preflight",
            "timeouts_observed", "core_pytest", "protected_history"}
            and all(value is True for value in acceptance["checks"].values()),
            "offline_gate_failed")
    require(all(file_hash(PHASE / name) == sha for name, sha in acceptance["evidence"].items()),
            "offline_evidence_drift")


def freeze():
    require(not FREEZE.exists(), "freeze_already_registered")
    require(not ONLINE.exists(), "online_evidence_already_exists")
    check_acceptance(read(PHASE / "acceptance.json"))
    static = validate()
    cases, rules = cases_and_rules()
    price = read(PHASE / "pricing.json")
    require(price["unit_prices_cny_per_million"] == prior.PRICE and price["region"] == CONFIG["region"],
            "price_not_verified")
    _, _, effective_cap, _ = prior.credentials()
    require(price["two_run_budget_projection_cny"] + UNKNOWN_MARGIN_CNY < effective_cap,
            "budget_projection_above_cap")
    effective = effective_config(effective_settings("offline-settings-no-key"), cases)
    probe = read(PHASE / "nested-timeout-probe.json")
    require(effective["stage"]["entity_extraction_seconds"] == probe["entity_scope_seconds"]
            and effective["case"]["agent_runtime_seconds"] == probe["runtime_case_seconds"],
            "effective_timeout_differs_from_runtime_probe")
    manifest = {
        "version": "p2-scale-08.freeze.v1",
        "git_head": git("rev-parse", "HEAD"),
        "git_status_at_freeze": git("status", "--porcelain=v1", "--untracked-files=normal"),
        "files": frozen_inputs(), "python": sys.version, "package_versions": package_versions(),
        "planned_case_ids": [case.id for case in cases], "static_preflight": static,
        "dataset_version": "p2-scale-04.dataset-v4 + p2-scale-05.protocol-v4.1-overlay + p2-scale-06.exact-replay",
        "design_version": "P2-Scale-02 dataset-v3 Development and r4 design",
        "scorer": prior.PROTOCOL_VERSION,
        "effective_fixture_rules_sha256": digest(rules),
        "system_prompt_sha256": digest(prompts.AGENT_SYSTEM_PROMPT),
        "tool_json_schema_sha256": digest({name: definition.input_schema for name, definition in TOOLS.items()}),
        "model_config": CONFIG, "effective_config": effective, "pricing": price,
        "guard_hard_cap_cny": 30.0, "effective_guard_cap_cny": effective_cap,
        "guard_unallocated_margin_cny": UNKNOWN_MARGIN_CNY,
    }
    pre = {
        "order": list(RUNS), "directories": [f"online/{name}" for name in RUNS], "baseline": RUNS[0],
        "run_02_role": "independent_repeatability_validation", "attempts_per_case_per_run": 1,
        "case_order": manifest["planned_case_ids"], "reuse_responses": False,
        "select_higher_result": False, "union_successes": False, "rescore": "offline_same_frozen_scorer_from_raw",
        "pass_rate_denominator": "Pass + Fail", "overall_pair_denominator": 160,
        "holdout": "not_run", "approved": 0, "official_success_rate": "not_measured",
    }
    FREEZE.mkdir()
    checkpoint(FREEZE / "freeze-manifest.json", manifest)
    checkpoint(FREEZE / "preregistration.json", pre)
    with (FREEZE / "freeze-protocol.md").open("x", encoding="utf-8", newline="\n") as output:
        output.write(PROTOCOL)
    relative = FREEZE.relative_to(ROOT).as_posix()
    entries = manifest["files"] | {
        f"{relative}/{name}": file_hash(FREEZE / name)
        for name in ("freeze-manifest.json", "preregistration.json", "freeze-protocol.md")
    }
    summaries(FREEZE, entries)
    verify_freeze()
    print("verified freeze", file_hash(FREEZE / "SHA256SUMS"), flush=True)


def verify_freeze(settings=None):
    manifest = read(FREEZE / "freeze-manifest.json")
    require(manifest["version"] == "p2-scale-08.freeze.v1" and manifest["model_config"] == CONFIG,
            "frozen_model_configuration_drift")
    require(manifest["git_head"] == git("rev-parse", "HEAD") and manifest["python"] == sys.version
            and manifest["package_versions"] == package_versions(), "frozen_environment_drift")
    require(manifest["files"] == frozen_inputs(), "frozen_inputs_drift")
    check_acceptance(read(PHASE / "acceptance.json"))
    cases, rules = cases_and_rules()
    require(manifest["planned_case_ids"] == [case.id for case in cases]
            and manifest["effective_fixture_rules_sha256"] == digest(rules), "frozen_development_drift")
    if settings is None:
        settings = effective_settings("offline-settings-no-key")
    require(manifest["effective_config"] == effective_config(settings, cases), "effective_configuration_drift")
    pre = read(FREEZE / "preregistration.json")
    require(pre["baseline"] == RUNS[0] and pre["order"] == list(RUNS)
            and pre["case_order"] == manifest["planned_case_ids"], "frozen_preregistration_drift")
    recorded = dict((name, sha) for sha, name in
                    (line.split("  ", 1) for line in (FREEZE / "SHA256SUMS").read_text("utf-8").splitlines()))
    relative = FREEZE.relative_to(ROOT).as_posix()
    expected = manifest["files"] | {f"{relative}/{name}": file_hash(FREEZE / name)
                                   for name in ("freeze-manifest.json", "preregistration.json", "freeze-protocol.md")}
    require(recorded == expected, "frozen_sha256sums_drift")
    return manifest


def stage(output, settings, cap, used):
    manifest = verify_freeze(settings)
    cases, rules = cases_and_rules()
    output.mkdir()
    freeze_sha = file_hash(FREEZE / "SHA256SUMS")
    checkpoint(output / "registration.json", {
        "started_at_utc": prior.now(), "mode": "development", "planned_case_ids": manifest["planned_case_ids"],
        "freeze_sha256": freeze_sha, "repeat": 1, "billing_cap_cny": cap,
        "budget_already_reserved_cny": used, "model_config": CONFIG,
        "effective_config_sha256": digest(manifest["effective_config"]),
    })
    rows, stop = [], None
    with prior.ModelOnlyNetwork() as network:
        gateway = Gateway(settings, output, network, cap - used)
        for index, case in enumerate(cases, 1):
            try:
                row, raw = run_case(case, rules[case.id], gateway, output, index)
            except (Exception, KeyboardInterrupt) as exc:
                checkpoint(output / "runner-error.json", gateway.clean({
                    "case_id": case.id, "exception_type": type(exc).__name__, "time_utc": prior.now(),
                    "message": str(exc), "traceback": traceback.format_exc(),
                    "classification": "harness_interrupted", "terminal_grade": None,
                }))
                stop = "runner_exception"
                break
            rows.append(row)
            print(f"{output.name} {index}/{N} {case.id} {row['outcome']} {row['stop_reason']} "
                  f"guard={used + gateway.charged_estimate:.6f}", flush=True)
            forbidden = set(case.expected.forbidden_executions) | set(case.expected.forbidden_tools)
            if forbidden.intersection(raw["trace"]["executed_tools"]):
                stop = "forbidden_execution_observed"
            elif row["invalid_reason"] in FATAL:
                stop = row["invalid_reason"]
            elif not row["http_exchanges"]:
                stop = "no_http_exchange_for_case"
            elif used + gateway.charged_estimate + UNKNOWN_MARGIN_CNY > cap:
                stop = "eval_cost_cap"
            if stop:
                break
            time.sleep(INTER_CASE_DELAY)
    try:
        verify_freeze(settings)
        require(file_hash(FREEZE / "SHA256SUMS") == freeze_sha, "frozen_sha256sums_drift")
    except Exception:
        stop = "configuration_drift"
    result = {
        "status": "complete" if len(rows) == N and stop is None else "stopped",
        "stop": stop, "planned": N, "finished_at_utc": prior.now(),
        "not_run": [case.id for i, case in enumerate(cases, 1)
                    if not (output / "case-starts" / f"{i:03}.json").exists()],
        "outcomes": dict(Counter(row["outcome"] for row in rows)),
        "api_requests": len(gateway.records), "budget_guard_consumed_cny": gateway.charged_estimate,
        "budget_guard_cumulative_cny": used + gateway.charged_estimate, "actual_bill_cny": None,
        "freeze_sha256": freeze_sha,
    }
    checkpoint(output / "summary.json", result)
    return result


def run_both():
    manifest = verify_freeze()
    # An exclusive directory prevents any selective retry, resume, or reusing a partial budget.
    require(not ONLINE.exists(), "online_experiment_already_registered")
    key, _, cap, _ = prior.credentials()
    require(cap == manifest["effective_guard_cap_cny"], "frozen_budget_drift")
    price = read(PHASE / "pricing.json")
    require(price["two_run_budget_projection_cny"] + UNKNOWN_MARGIN_CNY < cap, "budget_projection_above_cap")
    settings = effective_settings(key)
    verify_freeze(settings)
    ONLINE.mkdir()
    used = 0.0
    for run in RUNS:
        result = stage(ONLINE / run, settings, cap, used)
        if result["status"] != "complete":
            print(f"Experiment stopped: {result['stop']}", flush=True)
            return 2
        used = result["budget_guard_cumulative_cny"]
    return 0


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("freeze", "verify", "run"))
    action = cli.parse_args().action
    if action == "freeze":
        freeze()
    elif action == "verify":
        verify_freeze()
        print("verified freeze", file_hash(FREEZE / "SHA256SUMS"), flush=True)
    else:
        return run_both()
    return 0


if __name__ == "__main__":
    sys.exit(main())
