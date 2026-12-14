"""WS5: recompute all rates FROM the per-item records (rows_*.jsonl).

Success is recomputed as (stop_reason == 'completed' and verifier_accepted)
and cross-checked against the stored success flag; discrepancies are reported.
"""
import json
from collections import Counter, defaultdict
from pathlib import Path

BASE = Path("/home/hatch/workspace/codeagent-eval-rerun/results")


def load(set_name):
    rows = []
    for f in sorted((BASE / set_name).glob("rows_*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def rate(rows):
    n = len(rows)
    s = sum(1 for r in rows if r["_success_recomputed"])
    return {"n": n, "successes": s, "success_rate": (s / n if n else None)}


def block(rows):
    out = {"overall": rate(rows), "by_profile": {}, "by_category": {}}
    for p in sorted({r["profile"] for r in rows}):
        out["by_profile"][p] = rate([r for r in rows if r["profile"] == p])
    for c in sorted({r["category"] for r in rows}):
        out["by_category"][c] = rate([r for r in rows if r["category"] == c])
    return out


def main():
    result = {}
    all_rows = []
    for set_name in ("core", "extended"):
        rows = load(set_name)
        for r in rows:
            r["_success_recomputed"] = bool(r.get("stop_reason") == "completed" and r.get("verifier_accepted"))
        result[set_name] = {"rows": rows, "stats": block(rows)}
        all_rows += rows
    result["combined"] = {"rows": all_rows, "stats": block(all_rows)}

    discrepancies = [
        {"set": r["set"], "case_id": r["case_id"], "profile": r["profile"],
         "stored_success": r["success"], "recomputed_success": r["_success_recomputed"]}
        for r in all_rows if bool(r["success"]) != r["_success_recomputed"]
    ]
    failures = [
        {"set": r["set"], "case_id": r["case_id"], "category": r["category"], "profile": r["profile"],
         "stop_reason": r["stop_reason"], "verifier_reasons": r.get("verifier_reasons", []),
         "turns": r.get("turns"), "retried": r.get("retried", False)}
        for r in all_rows if not r["_success_recomputed"]
    ]
    stop_reasons = Counter(r["stop_reason"] for r in all_rows)
    summary = {
        "counts": {k: len(v["rows"]) for k, v in result.items() if k != "combined"},
        "core": result["core"]["stats"],
        "extended": result["extended"]["stats"],
        "combined": result["combined"]["stats"],
        "stop_reason_counts_all": dict(stop_reasons),
        "success_flag_discrepancies": discrepancies,
        "failures": failures,
    }
    (BASE / "recomputed_metrics.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("counts", "core", "extended", "combined")}, ensure_ascii=False, indent=1))
    print("discrepancies:", len(discrepancies), "failures:", len(failures))
    print("stop reasons:", dict(stop_reasons))


if __name__ == "__main__":
    main()
