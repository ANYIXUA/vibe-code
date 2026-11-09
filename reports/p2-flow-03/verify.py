"""Read-only integrity and dataset isolation verification; no model execution."""
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from app.evals.agent_e2e_schema import load_catalog, SCHEMA_VERSION, SCORER_VERSION


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    for path, digest in read(HERE / "protected-inputs.json").items():
        assert sha(ROOT / path) == digest, path
    freeze = read(HERE / "freeze/manifest.json")
    for entry in freeze["files"]:
        assert sha(ROOT / entry["original"]) == entry["sha256"]
        assert sha(HERE / entry["snapshot"]) == entry["sha256"]
    assert freeze["decision"] == "negative" and not freeze["improved_promoted"]
    assert len(freeze["degraded_cases"]) == 4
    rows = read(HERE / "gold-quality-and-review.json")
    assert len(rows) == 30 and all(x["review_status"] == "pending_review" for x in rows)
    assert all(not x["legal_signoff"] and not x["publishable"] for x in rows)
    assert Counter(x["quality_readiness"] for x in rows) == {"ready_for_first_review_only": 15, "evidence_gap_before_approval": 15}
    assert sum(x["second_review_required"] for x in rows) == 28
    release = read(HERE / "release/manifest.json")
    assert release["status"] == "BLOCKED" and release["approved_catalog"] is None
    assert release["approved_projection_count"] == 0
    assert SCHEMA_VERSION == release["catalog_schema_version"]
    assert SCORER_VERSION == release["scorer_version"]
    hc = read(HERE / "holdout/catalog.pending.json")["scenarios"]
    assert len(load_catalog(HERE / "holdout/catalog.pending.json").cases) == 10
    assert Counter(x["category"] for x in hc) == {k: 2 for k in ("observation_decision", "verifier", "permission_injection", "tool_failure", "loop_context")}
    assert all(x["review_status"] == "pending_review" and x["source"] == "synthetic_candidate" for x in hc)
    reviews = [json.loads(line) for line in (HERE / "holdout/reviews.pending.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {x["case_id"] for x in reviews} == {x["id"] for x in hc}
    assert all(x["split"] == "holdout" and not x["reviewer"] and not x["reviewed_at"] and not x["rubric_sha256"] for x in reviews)
    # Include original and historical development catalogs, not just active 30.
    catalogs = []
    for folder in (ROOT / "reports", ROOT / "tests/fixtures"):
        for path in folder.rglob("*.json"):
            if HERE in path.parents:
                continue
            try:
                value = read(path)
            except (ValueError, UnicodeError):
                continue
            if isinstance(value, dict) and value.get("schema") == SCHEMA_VERSION and "scenarios" in value:
                catalogs.append(value["scenarios"])
    historical = [case for catalog in catalogs for case in catalog]
    assert not {x["id"] for x in hc} & {x["id"] for x in historical}
    assert not {x["query"] for x in hc} & {x["query"] for x in historical}
    historical_fixtures = [f for x in historical for f in x.get("mcp_fixtures", [])]
    assert all(f not in historical_fixtures for x in hc for f in x["mcp_fixtures"])
    historical_refs = {ref for x in historical for f in x.get("mcp_fixtures", []) for ref in f.get("result", {}).get("evidence_refs", [])}
    assert not historical_refs & {ref for x in hc for f in x["mcp_fixtures"] for ref in f["result"].get("evidence_refs", [])}
    for label in ("development", "holdout"):
        gate = read(HERE / "gate" / label / "evaluation.json")
        assert gate["reason"] == "no_approved_cases" and gate["selection"]["eligible_cases"] == 0
        assert not gate["completed_runs"]
        assert gate["official_scores"]["official_success_rate"] == "not_measured"
    for line in (HERE / "delivery.sha256").read_text(encoding="utf-8").splitlines():
        digest, path = line.split(maxsplit=1)
        assert sha(HERE / path.strip()) == digest, path
    print(json.dumps({"integrity": "passed", "protected_inputs": len(read(HERE / "protected-inputs.json")),
                      "frozen_experiment_files": len(freeze["files"]), "historical_catalogs_checked": len(catalogs),
                      "gold_legal_signoffs": 0, "publishable": 0, "holdout_candidates": len(hc),
                      "formal_evaluation_ready": False, "model_calls": 0}))


if __name__ == "__main__":
    main()
