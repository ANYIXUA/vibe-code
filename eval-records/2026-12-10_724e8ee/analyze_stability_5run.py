"""FINAL 5-run stability analysis for the CodeAgent end-to-end re-runs.

Recomputes every figure from per-trial rows of the 5 valid runs only
(Run 1: results/, Runs 2-5: results_run{2..5}/, sets core/ + extended/).
Success := stop_reason == 'completed' AND verifier_accepted; stored
`success` flags are cross-checked, not trusted. Invalid material
(*_invalid_* dirs, results_run6/) is never touched.
Writes stability_metrics_5run.json and prints a full text summary.
"""
import json
import statistics
from collections import defaultdict
from pathlib import Path

BASE = Path("/home/hatch/workspace/codeagent-eval-rerun")
RUN_ROOTS = {1: BASE / "results"} | {i: BASE / f"results_run{i}" for i in range(2, 6)}
SETS = ("core", "extended")
PROFILES = ("tight", "balanced", "roomy")


def load_rows(root, set_name):
    rows = []
    d = root / set_name
    for f in sorted(d.glob("rows_*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def recomputed_success(r):
    return r.get("stop_reason") == "completed" and r.get("verifier_accepted") is True


def rate(rows):
    n = len(rows)
    s = sum(1 for r in rows if r["_ok"])
    return {"n": n, "successes": s, "rate": (s / n if n else None)}


def block(rows):
    out = {"overall": rate(rows), "by_profile": {}}
    for p in PROFILES:
        out["by_profile"][p] = rate([r for r in rows if r["profile"] == p])
    return out


def agg_stats(per_run_rates):
    vals = [x for x in per_run_rates if x is not None]
    return {
        "mean": statistics.mean(vals),
        "stdev_sample": statistics.stdev(vals) if len(vals) > 1 else 0.0,
        "min": min(vals),
        "max": max(vals),
    }


def main():
    runs = {}
    all_cells = defaultdict(list)  # (set, case_id, profile) -> [bool per run]
    discrepancies = 0
    pin_failures = 0
    anomaly_rows = []
    total_tokens_all = 0

    for run_no, root in sorted(RUN_ROOTS.items()):
        run_data = {"sets": {}, "tokens": 0}
        combined = []
        for set_name in SETS:
            rows = load_rows(root, set_name)
            for r in rows:
                r["_ok"] = recomputed_success(r)
                if bool(r.get("success")) != r["_ok"]:
                    discrepancies += 1
                if not (r.get("model_pin_verified") is True and set(r.get("response_models") or []) == {"glm-5.1"}):
                    pin_failures += 1
                if r.get("stop_reason") not in ("completed",) and not r["_ok"]:
                    # record non-completed stop reasons for the anomaly note
                    if r.get("stop_reason") in ("harness_exception", "model_bad_request"):
                        anomaly_rows.append((run_no, set_name, r.get("case_id"), r.get("profile"), r.get("stop_reason")))
                all_cells[(set_name, r["case_id"], r["profile"])].append(r["_ok"])
                run_data["tokens"] += int(r.get("total_tokens") or 0)
            run_data["sets"][set_name] = block(rows)
            combined.extend(rows)
        run_data["combined"] = block(combined)
        total_tokens_all += run_data["tokens"]
        runs[run_no] = run_data

    # Aggregates across the 5 runs
    aggregates = {}
    for label, getter in [
        ("core", lambda rd: rd["sets"]["core"]["overall"]),
        ("extended", lambda rd: rd["sets"]["extended"]["overall"]),
        ("combined", lambda rd: rd["combined"]["overall"]),
    ]:
        tot_n = sum(getter(rd)["n"] for rd in runs.values())
        tot_s = sum(getter(rd)["successes"] for rd in runs.values())
        aggregates[label] = {
            "total_trials": tot_n,
            "total_successes": tot_s,
            "pooled_rate": tot_s / tot_n if tot_n else None,
            "per_run_rate_stats": agg_stats([getter(rd)["rate"] for rd in runs.values()]),
        }
    tier_aggregates = {}
    for p in PROFILES:
        tot_n = sum(rd["combined"]["by_profile"][p]["n"] for rd in runs.values())
        tot_s = sum(rd["combined"]["by_profile"][p]["successes"] for rd in runs.values())
        tier_aggregates[p] = {
            "total_trials": tot_n,
            "total_successes": tot_s,
            "pooled_rate": tot_s / tot_n if tot_n else None,
            "per_run_rate_stats": agg_stats([rd["combined"]["by_profile"][p]["rate"] for rd in runs.values()]),
        }

    # Cell classification (84 cells expected)
    always_pass, always_fail, flaky = [], [], []
    for cell, outcomes in sorted(all_cells.items()):
        k = sum(outcomes)
        entry = {"set": cell[0], "case_id": cell[1], "profile": cell[2], "passes": k, "runs_seen": len(outcomes)}
        if k == len(outcomes) == 5:
            always_pass.append(entry)
        elif k == 0:
            always_fail.append(entry)
        else:
            flaky.append(entry)

    out = {
        "runs": {str(k): v for k, v in runs.items()},
        "aggregates": aggregates,
        "tier_aggregates": tier_aggregates,
        "cells": {"n_cells": len(all_cells), "always_pass": always_pass, "always_fail": always_fail, "flaky": flaky},
        "tokens_total": total_tokens_all,
        "stored_vs_recomputed_discrepancies": discrepancies,
        "pin_failures": pin_failures,
        "anomaly_rows": anomaly_rows,
    }
    (BASE / "stability_metrics_5run.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    def pct(x):
        return f"{x * 100:.1f}%"

    print("=== PER-RUN ===")
    for run_no, rd in runs.items():
        c = rd["combined"]["overall"]
        print(f"Run {run_no}: COMBINED {c['successes']}/{c['n']} = {pct(c['rate'])} | CORE {rd['sets']['core']['overall']['successes']}/{rd['sets']['core']['overall']['n']} | EXT {rd['sets']['extended']['overall']['successes']}/{rd['sets']['extended']['overall']['n']} | tokens {rd['tokens']}")
        for p in PROFILES:
            t = rd["combined"]["by_profile"][p]
            print(f"    {p}: {t['successes']}/{t['n']} = {pct(t['rate'])}")
    print("=== AGGREGATES (5 runs) ===")
    for label in ("core", "extended", "combined"):
        a = aggregates[label]
        s = a["per_run_rate_stats"]
        print(f"{label}: pooled {a['total_successes']}/{a['total_trials']} = {pct(a['pooled_rate'])} | per-run mean {pct(s['mean'])} ± {pct(s['stdev_sample'])} (range {pct(s['min'])}–{pct(s['max'])})")
    for p in PROFILES:
        a = tier_aggregates[p]
        s = a["per_run_rate_stats"]
        print(f"tier {p}: pooled {a['total_successes']}/{a['total_trials']} = {pct(a['pooled_rate'])} | per-run mean {pct(s['mean'])} ± {pct(s['stdev_sample'])} (range {pct(s['min'])}–{pct(s['max'])})")
    print(f"=== CELLS: {len(all_cells)} total | always-pass {len(always_pass)} | always-fail {len(always_fail)} | flaky {len(flaky)} ===")
    print("ALWAYS-FAIL:")
    for e in always_fail:
        print(f"  [{e['set']}] {e['case_id']} / {e['profile']} (0/5)")
    print("FLAKY:")
    for e in sorted(flaky, key=lambda x: (x["passes"], x["case_id"], x["profile"])):
        print(f"  [{e['set']}] {e['case_id']} / {e['profile']} ({e['passes']}/5)")
    print(f"=== TOKENS total: {total_tokens_all} ===")
    print(f"discrepancies stored-vs-recomputed: {discrepancies} | pin failures: {pin_failures} | anomaly rows: {len(anomaly_rows)}")
    for a in anomaly_rows:
        print("  ANOMALY:", a)
    cell_runs_seen = {e["runs_seen"] for e in always_pass + always_fail + flaky}
    print("cell runs_seen values:", cell_runs_seen)


if __name__ == "__main__":
    main()
