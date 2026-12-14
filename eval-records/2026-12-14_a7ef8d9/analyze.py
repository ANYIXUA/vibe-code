"""Analyze 2026-12-14 single live run vs old 5-run stability cells."""
import collections
import glob
import json
from pathlib import Path

NEW = Path("/home/hatch/workspace/codeagent-eval-20261214")
OLD = Path("/home/hatch/workspace/codeagent-eval-rerun")


def load(root, set_name):
    rows = []
    for f in sorted(glob.glob(str(root / "results" / set_name / "rows_*.jsonl"))):
        rows += [json.loads(l) for l in open(f, encoding="utf-8") if l.strip()]
    return rows


rows = load(NEW, "core") + load(NEW, "extended")
assert len(rows) == 84, len(rows)
keys = [(r["set"], r["case_id"], r["profile"]) for r in rows]
assert len(set(keys)) == 84


def rate(rs):
    return {"n": len(rs), "successes": sum(r["success"] for r in rs),
            "rate": round(sum(r["success"] for r in rs) / len(rs), 4) if rs else None}


out = {"overall": rate(rows)}
for s in ("core", "extended"):
    out[s] = rate([r for r in rows if r["set"] == s])
    out[s + "_by_profile"] = {p: rate([r for r in rows if r["set"] == s and r["profile"] == p])
                              for p in ("tight", "balanced", "roomy")}
out["by_profile"] = {p: rate([r for r in rows if r["profile"] == p])
                     for p in ("tight", "balanced", "roomy")}
out["by_category"] = {c: rate([r for r in rows if r["category"] == c])
                      for c in sorted({r["category"] for r in rows})}
out["stop_reasons"] = dict(collections.Counter(r["stop_reason"] for r in rows))
out["pin_verified"] = sum(r["model_pin_verified"] for r in rows)
out["response_models"] = {",".join(k): v for k, v in
                          collections.Counter(tuple(r["response_models"]) for r in rows).items()}
out["retried"] = sum(bool(r.get("retried")) for r in rows)
known = [r for r in rows if r["total_tokens"] is not None]
out["tokens"] = {"known_rows": len(known), "total_known": sum(r["total_tokens"] for r in known),
                 "avg_known": round(sum(r["total_tokens"] for r in known) / len(known), 1),
                 "avg_turns": round(sum(r["turns"] for r in rows) / len(rows), 2)}
out["failures"] = [{"set": r["set"], "case_id": r["case_id"], "profile": r["profile"],
                    "stop_reason": r["stop_reason"], "verifier_reasons": r["verifier_reasons"],
                    "turns": r["turns"], "total_tokens": r["total_tokens"]}
                   for r in sorted(rows, key=lambda r: (r["set"], r["case_id"], r["profile"]))
                   if not r["success"]]

cells = json.loads((OLD / "stability_metrics_5run.json").read_text())["cells"]
new_by_key = {(r["set"], r["case_id"], r["profile"]): r for r in rows}
cmp = {}
for label in ("always_pass", "always_fail", "flaky"):
    lst = []
    for c in cells[label]:
        r = new_by_key[(c["set"], c["case_id"], c["profile"])]
        lst.append({"set": c["set"], "case_id": c["case_id"], "profile": c["profile"],
                    "old_passes": c["passes"], "new_success": r["success"],
                    "new_stop_reason": r["stop_reason"],
                    "new_verifier_reasons": r["verifier_reasons"]})
    cmp[label] = {"n": len(lst), "new_pass": sum(x["new_success"] for x in lst), "cells": lst}
out["cell_comparison"] = cmp

# attempts integrity
atts = []
for s in ("core", "extended"):
    for f in sorted(glob.glob(str(NEW / "results" / s / "attempts_*.jsonl"))):
        atts += [json.loads(l) for l in open(f, encoding="utf-8") if l.strip()]
out["attempts"] = {"n": len(atts), "exceptions": sum(bool(a["exception"]) for a in atts),
                   "network_failures": sum(bool(a["network_failure"]) for a in atts)}

(NEW / "metrics.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
print(json.dumps({k: out[k] for k in ("overall", "core", "extended", "by_profile",
      "by_category", "stop_reasons", "pin_verified", "tokens", "attempts")},
      ensure_ascii=False, indent=1))
for label in ("always_pass", "always_fail", "flaky"):
    c = cmp[label]
    print(label, c["n"], "new_pass", c["new_pass"])
    for x in c["cells"]:
        if (label == "always_pass" and not x["new_success"]) or \
           (label == "always_fail" and x["new_success"]) or label == "flaky":
            print("  ", x["set"], x["case_id"], x["profile"], "old", x["old_passes"],
                  "/5 new", x["new_success"], x["new_stop_reason"], x["new_verifier_reasons"])
