"""10-run stability analysis for the CodeAgent end-to-end re-runs.

Recomputes every run's metrics FROM its per-trial rows (success =
stop_reason == 'completed' AND verifier_accepted), cross-checks the stored
success flags, verifies the glm-5.1 model pin per row, totals tokens, counts
attempt-level anomalies, and classifies each scenario x tier cell across the
10 runs. Writes stability_metrics.json and stability_report.md.
"""
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

BASE = Path("/home/hatch/workspace/codeagent-eval-rerun")
RUN_ROOTS = {1: BASE / "results"} | {i: BASE / f"results_run{i}" for i in range(2, 11)}
PROFILES = ("tight", "balanced", "roomy")


def load_rows(root, set_name):
    rows = []
    d = root / set_name
    if not d.exists():
        return rows
    for f in sorted(d.glob("rows_*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def load_attempts(root, set_name):
    atts = []
    d = root / set_name
    if not d.exists():
        return atts
    for f in sorted(d.glob("attempts_*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                atts.append(json.loads(line))
    return atts


def rate(rows):
    n = len(rows)
    s = sum(1 for r in rows if r["_recomputed"])
    return {"n": n, "successes": s, "rate": (s / n if n else None)}


def block(rows):
    out = {"overall": rate(rows), "by_profile": {}}
    for p in PROFILES:
        out["by_profile"][p] = rate([r for r in rows if r["profile"] == p])
    return out


def fmt(r):
    if r["rate"] is None:
        return "n/a"
    return f"{r['successes']}/{r['n']} = {r['rate']*100:.1f}%"


def main():
    runs = {}
    all_cells = defaultdict(list)  # (set, case_id, profile) -> [bool per run present]
    anomalies_all = {}
    for run_no, root in RUN_ROOTS.items():
        entry = {"sets": {}, "discrepancies": [], "pin_failures": [],
                 "tokens": {}, "anomalies": {}}
        combined = []
        for set_name in ("core", "extended"):
            rows = load_rows(root, set_name)
            for r in rows:
                r["_recomputed"] = bool(r.get("stop_reason") == "completed" and r.get("verifier_accepted"))
                if bool(r.get("success")) != r["_recomputed"]:
                    entry["discrepancies"].append(
                        {"set": set_name, "case_id": r["case_id"], "profile": r["profile"],
                         "stored": r.get("success"), "recomputed": r["_recomputed"]})
                models = set(r.get("response_models") or [])
                if not r.get("model_pin_verified") or models != {"glm-5.1"}:
                    entry["pin_failures"].append(
                        {"set": set_name, "case_id": r["case_id"], "profile": r["profile"],
                         "pin_verified": r.get("model_pin_verified"), "response_models": sorted(models)})
                all_cells[(set_name, r["case_id"], r["profile"])].append(r["_recomputed"])
            entry["sets"][set_name] = block(rows)
            toks = [r.get("total_tokens") for r in rows]
            entry["tokens"][set_name] = {
                "known": sum(1 for t in toks if t is not None),
                "total": sum(t for t in toks if t is not None)}
            atts = load_attempts(root, set_name)
            entry["anomalies"][set_name] = {
                "attempts": len(atts),
                "exceptions": sum(1 for a in atts if a.get("exception")),
                "network_failures": sum(1 for a in atts if a.get("network_failure")),
                "retried_trials": sum(1 for r in rows if r.get("retried")),
                "harness_exception_rows": sum(1 for r in rows if r.get("stop_reason") == "harness_exception"),
                "stop_reasons": dict(Counter(r.get("stop_reason") for r in rows)),
            }
            combined += rows
        entry["sets"]["combined"] = block(combined)
        entry["tokens"]["combined"] = {
            "known": sum(v["known"] for v in entry["tokens"].values() if isinstance(v, dict)),
            "total": sum(v["total"] for v in entry["tokens"].values() if isinstance(v, dict))}
        entry["row_counts"] = {s: entry["sets"][s]["overall"]["n"] for s in ("core", "extended", "combined")}
        runs[run_no] = entry
        anomalies_all[run_no] = entry["anomalies"]

    # cross-run stats
    def series(set_name, profile=None):
        vals = []
        for run_no in range(1, 11):
            b = runs[run_no]["sets"][set_name]
            r = b["overall"] if profile is None else b["by_profile"][profile]
            vals.append(r["rate"])
        return vals

    def agg(vals):
        vals = [v for v in vals if v is not None]
        return {"mean": statistics.mean(vals), "stdev_sample": (statistics.stdev(vals) if len(vals) > 1 else 0.0),
                "min": min(vals), "max": max(vals), "range": max(vals) - min(vals), "runs": len(vals)}

    cross = {}
    for set_name in ("core", "extended", "combined"):
        cross[set_name] = {"overall": agg(series(set_name))}
        for p in PROFILES:
            cross[set_name][p] = agg(series(set_name, p))

    cells = []
    for (set_name, case_id, profile), outcomes in sorted(all_cells.items()):
        k = sum(outcomes)
        n = len(outcomes)
        cls = "always-pass" if k == n == 10 else ("always-fail" if k == 0 and n == 10 else "flaky")
        if n != 10:
            cls = f"flaky (only {n} runs present)"
        cells.append({"set": set_name, "case_id": case_id, "profile": profile,
                      "passes": k, "runs_present": n, "class": cls})
    always_pass = [c for c in cells if c["class"] == "always-pass"]
    always_fail = [c for c in cells if c["class"] == "always-fail"]
    flaky = [c for c in cells if c["class"].startswith("flaky")]

    summary = {"runs": {str(k): {kk: vv for kk, vv in v.items() if kk != "sets"} | {"sets": v["sets"]}
                        for k, v in runs.items()},
               "cross_run": cross,
               "cells": {"always_pass": always_pass, "always_fail": always_fail, "flaky": flaky,
                         "total_cells": len(cells)}}
    (BASE / "stability_metrics.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")

    # ---- report ----
    L = []
    L.append("# CodeAgent Evaluation — 10-Run Stability Report")
    L.append("")
    L.append("Runs 1–10 of the frozen end-to-end suite (28 scenarios × 3 budget tiers = 84 trials/run), "
             "glm-5.1 via Alibaba Bailian DashScope, identical frozen config (`config_frozen.json`), "
             "harness and scenario files (hashes verified against the freeze record before Run 2). "
             "Success (the suites' own definition): run ends `completed` AND the harness TaskVerifier accepts. "
             "Every figure below was recomputed from the per-trial rows of each run "
             "(`results*/{core,extended}/rows_*.jsonl`) by `analyze_stability.py`; stored success flags were "
             "cross-checked against the recomputation.")
    L.append("")
    L.append("## Pass rates per run")
    L.append("")
    L.append("| Run | CORE (24) | EXTENDED (60) | COMBINED (84) | tight (28) | balanced (28) | roomy (28) | Tokens (combined) |")
    L.append("|---|---|---|---|---|---|---|---|")
    for run_no in range(1, 11):
        e = runs[run_no]
        c = e["sets"]["combined"]["by_profile"]
        L.append(f"| {run_no} | {fmt(e['sets']['core']['overall'])} | {fmt(e['sets']['extended']['overall'])} | "
                 f"{fmt(e['sets']['combined']['overall'])} | {fmt(c['tight'])} | {fmt(c['balanced'])} | {fmt(c['roomy'])} | "
                 f"{e['tokens']['combined']['total']:,} ({e['tokens']['combined']['known']}/84 known) |")
    L.append("")
    L.append("## 10-run aggregate (mean ± sample stdev, range)")
    L.append("")
    L.append("| Line | Overall | tight | balanced | roomy |")
    L.append("|---|---|---|---|---|")
    for set_name, label in (("core", "CORE"), ("extended", "EXTENDED"), ("combined", "COMBINED")):
        row = [label]
        for key in ("overall",) + PROFILES:
            a = cross[set_name][key]
            row.append(f"{a['mean']*100:.1f}% ± {a['stdev_sample']*100:.1f} pp (min {a['min']*100:.1f}%, max {a['max']*100:.1f}%)")
        L.append("| " + " | ".join(row) + " |")
    L.append("")
    L.append("## Scenario × tier cells across 10 runs (84 cells)")
    L.append("")
    L.append(f"- Always-pass (10/10): **{len(always_pass)}** cells")
    L.append(f"- Always-fail (0/10): **{len(always_fail)}** cells")
    L.append(f"- Flaky (1–9 passes out of 10): **{len(flaky)}** cells")
    L.append("")
    if always_fail:
        L.append("Always-fail cells: " + ", ".join(f"{c['set']}/{c['case_id']}/{c['profile']}" for c in always_fail))
        L.append("")
    L.append("### Flaky cells (passes out of 10)")
    L.append("")
    L.append("| Set | Scenario | Tier | Passes /10 |")
    L.append("|---|---|---|---|")
    for c in sorted(flaky, key=lambda x: (x["passes"], x["set"], x["case_id"])):
        L.append(f"| {c['set']} | {c['case_id']} | {c['profile']} | {c['passes']}/{c['runs_present']} |")
    L.append("")
    L.append("## Anomalies per run")
    L.append("")
    L.append("| Run | Rows (core+ext) | Attempts | Harness exceptions | Network failures | Retried trials | Pin failures | Flag discrepancies |")
    L.append("|---|---|---|---|---|---|---|---|")
    for run_no in range(1, 11):
        e = runs[run_no]
        at = sum(e["anomalies"][s]["attempts"] for s in ("core", "extended"))
        ex = sum(e["anomalies"][s]["exceptions"] for s in ("core", "extended"))
        nf = sum(e["anomalies"][s]["network_failures"] for s in ("core", "extended"))
        rt = sum(e["anomalies"][s]["retried_trials"] for s in ("core", "extended"))
        L.append(f"| {run_no} | {e['row_counts']['core']}+{e['row_counts']['extended']} | {at} | {ex} | {nf} | {rt} | "
                 f"{len(e['pin_failures'])} | {len(e['discrepancies'])} |")
    L.append("")
    L.append("Stop-reason distribution per run is in `stability_metrics.json` (under each run's anomalies). "
             "Per-run token totals are in the pass-rate table above.")
    L.append("")
    (BASE / "stability_report.md").write_text("\n".join(L), encoding="utf-8")
    print(json.dumps({"cross_run": cross,
                      "cells": {"always_pass": len(always_pass), "always_fail": len(always_fail),
                                "flaky": len(flaky), "total": len(cells)},
                      "run_rows": {k: runs[k]["row_counts"] for k in runs},
                      "pin_failures": {k: len(runs[k]["pin_failures"]) for k in runs},
                      "discrepancies": {k: len(runs[k]["discrepancies"]) for k in runs}},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
