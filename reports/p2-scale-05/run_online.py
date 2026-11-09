"""Run Scale-04 v4 Development on the pinned Beijing endpoint and retain raw evidence."""
from hashlib import sha256
from pathlib import Path
import argparse
import statistics
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE.parent / "p2-scale-04"), str(ROOT)]
import run_bailian as prior
from protocol import V4, TOOLS, file_hash, read, save

PREFLIGHT_OUTPUT = HERE / "online-preflight-v3"
DEVELOPMENT_OUTPUT = HERE / "dev-run-001-bailian"
OVERLAY = HERE / "protocol-v4.1-overlay.json"


def development_rules():
    rules = read(V4 / "protocol.json")
    for case_id, aliases in read(OVERLAY).items():
        rules[case_id]["queries"]["search_knowledge_base"].update(aliases)
    return rules


def preflight_checks(row, trace, exchanges):
    return {
        "real_pinned_response": any(r["status"] == 200 and not r["failure"] and r["request_id"]
                                    and r["usage"] is not None and r["returned_model"] == prior.MODEL
                                    for r in exchanges),
        "runtime_trace": bool(trace["event_records"] and trace["model_call_records"]),
        "score_generated": "grade" in row and row["outcome"] in {"Pass", "Fail"},
        "fixture_contract_intact": not row["grade"]["invalid_harness"] if "grade" in row else False,
    }


def run(mode, output):
    key, source, cap, project_limit = prior.credentials()
    settings = prior.isolated_settings(key)
    cases = prior.load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases
    rules = development_rules()
    by_id = {case.id: case for case in cases}
    if len(cases) != 160 or len(by_id) != 160 or set(rules) != set(by_id) or any(
        not c.id.startswith("dev-") or c.review_status != "pending_review" for c in cases
    ):
        raise ValueError("development_catalog_scope_changed")
    locks = prior.lock_files() | {p.relative_to(ROOT).as_posix(): file_hash(p)
                                 for p in (Path(__file__).resolve(), OVERLAY)}
    base = read(prior.HERE / "online-preflight-v1/model-config.json")
    config = base | {"billing_cap_cny": cap, "configured_budget_found": project_limit, "credential_source": source,
                     "python": sys.version, "runtime_commit": prior.subprocess.check_output(
                         ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                     "dataset": "p2-scale-04.dataset-v4 + p2-scale-05.protocol-v4.1-overlay",
                     "freeze_digest": sha256(prior.json.dumps(locks, sort_keys=True).encode()).hexdigest(),
                     "budget_method": "peak rates without discounts, unknown usage conservatively reserved"}
    budget = prior.historical_estimate()
    prior_cost = sum(read(path)["budget_guard_consumed_cny"] for path in (
        HERE / "online-preflight-v1/summary.json", HERE / "online-preflight-v2/summary.json",
    ) if path.is_file())
    if mode == "development":
        pre = read(PREFLIGHT_OUTPUT / "summary.json")
        if pre["status"] != "passed":
            raise ValueError("preflight_not_passed")
        if locks != read(PREFLIGHT_OUTPUT / "execution-lock.json") or config != read(PREFLIGHT_OUTPUT / "model-config.json"):
            raise ValueError("preflight_configuration_drift")
        prior_cost += pre["budget_guard_consumed_cny"]
        budget["preflight_guard_cny"] = prior_cost
        budget["preflight_extrapolated_cny"] = pre["budget_guard_consumed_cny"] / pre["planned"] * len(cases) * 1.25
        projected = prior_cost + max(budget["estimated_peak_cny"], budget["preflight_extrapolated_cny"])
        if projected > cap:
            raise ValueError("estimated_development_cost_above_budget")

    selected = [by_id[cid] for cid in prior.PREFLIGHT] if mode == "preflight" else cases
    output.mkdir(exist_ok=False)
    save(output / "execution-lock.json", locks)
    save(output / "model-config.json", config)
    save(output / "registration.json", {"started_at_utc": prior.now(), "mode": mode,
          "planned_case_ids": [c.id for c in selected], "budget": budget, "freeze_state": "frozen",
          "preflight_rule": "real response, runtime trace and score for each case, and observed technical coverage across the five cases",
          "network": "pinned DashScope only; in-memory SQLite and synthetic MCP fixtures"})

    rows, gates, observations = [], {}, []
    cost_by_case = []
    stop = None
    with prior.ModelOnlyNetwork() as network:
        gateway = prior.RecordedGateway(settings, output, network, cap - prior_cost)
        for index, case in enumerate(selected, 1):
            begin, before_cost = len(gateway.records), gateway.charged_estimate
            row = prior.run_one(case, rules[case.id], gateway, output, index)
            rows.append(row)
            cost_by_case.append(gateway.charged_estimate - before_cost)
            print(f"{mode} {index}/{len(selected)} {case.id} {row['outcome']} {row.get('stop_reason')} "
                  f"guard={gateway.charged_estimate:.5f}", flush=True)
            if mode == "preflight":
                path = output / "traces" / f"{index:03}.json"
                trace = read(path)["trace"] if path.is_file() else {"event_records": [], "model_call_records": []}
                exchanges = gateway.records[begin:]
                gates[case.id] = preflight_checks(row, trace, exchanges)
                observations.extend(trace["event_records"])
            if row["invalid_reason"] in prior.FATAL_CODES | {"eval_cost_cap", "runner_exception"}:
                stop = row["invalid_reason"]
                break
            if mode == "development" and index % 5 == 0:
                per_case = max(budget["estimated_peak_cny"] / len(cases), statistics.mean(cost_by_case) * 1.25)
                projection = prior_cost + gateway.charged_estimate + (len(cases) - index) * per_case
                if projection > cap:
                    stop = "projected_total_above_budget"
                    break
            time.sleep(.5)
    coverage = {}
    if mode == "preflight":
        coverage = {
            "native_tool_calls": any(r["has_tool_calls"] for r in gateway.records),
            "gateway_policy": any(e["event"] == "tool_policy_decided" for e in observations),
            "fixture_matches": any(r["matched"] for r in rows),
            "verifier_ran": any(r.get("verifier_accepted") is not None for r in rows),
        }
        if not all(coverage.values()) or not all(all(g.values()) for g in gates.values()):
            stop = stop or "preflight_technical_checks_failed"
    passed = len(rows) == len(selected) and stop is None
    save(output / "summary.json", {"status": "passed" if passed else "stopped", "stop": stop,
         "finished_at_utc": prior.now(), "planned": len(selected), "not_run": [c.id for c in selected[len(rows):]],
         "gates": gates, "coverage": coverage, "metrics": prior.diagnostics(rows, gateway.records),
         "budget_guard_consumed_cny": gateway.charged_estimate, "cost_by_case_cny": cost_by_case,
         "budget": budget})
    return 0 if passed else 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("preflight", "development"))
    mode = parser.parse_args().mode
    sys.exit(run(mode, PREFLIGHT_OUTPUT if mode == "preflight" else DEVELOPMENT_OUTPUT))
