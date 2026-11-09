# -*- coding: utf-8 -*-
"""P2-Scale-01 automatic quality check (evaluator-side only; no model runs).

Usage:
  python tools/quality_check.py --batch batches/dev-s01-batch01 --gate

Checks:
  S1 production schema validation  : load_catalog on the generated pending catalog
  S2 route replay determinism      : each declared design route replayed 2x through
                                     the production FixtureMCP; every step must match
                                     a fresh one-shot fixture; collected evidence refs
                                     must cover the case's required_refs; no leftover
                                     EVAL_FIXTURE_UNMATCHED; two replays identical
  S3 content digest binding        : routes file sha256(case) == recomputed canonical sha
  S4 holdout isolation             : no case id/query/fixture result/evidence ref shared
                                     with the pilot-exposed holdout corpus
  S5 duplicate triage vs corpus    : exact-duplicate ban; difflib ratio >= 0.97 = fail,
                                     others reported as triage only
  S6 quota accounting              : primary_category counts vs coverage plan (dev side)
  S7 spec-dimension coverage       : every P2-Scale-01 dimension appears in batch 1
  G  gate                          : counters + corpus integrity hashes; exit 1 on failure

The script is read-only: it never mutates catalogs, fixtures or history.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCALE = HERE.parent
ROOT = SCALE.parent.parent  # repository root of vibe-code-gold-02
sys.path.insert(0, str(ROOT))

from app.evals.agent_e2e_schema import load_catalog  # noqa: E402
from app.evals.agent_e2e_fixture import FixtureMCP  # noqa: E402
from app.services.codeagent_mcp_tools import list_mcp_tools  # noqa: E402

sys.path.insert(0, str(HERE))
from scale_lib import SPEC_VERSION, canonical_case_sha  # noqa: E402

CORPUS = [
    ("development_batch01", ROOT / "tests/fixtures/agent_e2e_candidates/p2_gold_02_batch01.pending.json"),
    ("development_batch02", ROOT / "tests/fixtures/agent_e2e_candidates/p2_gold_02_batch02.pending.json"),
    ("holdout_flow03_internal_pilot", ROOT / "reports/p2-flow-05/freeze/holdout.catalog.pending.json"),
]
UNMATCHED_CODE = "EVAL_FIXTURE_UNMATCHED"
DUP_RATIO_FAIL = 0.97


def now_utc() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def load_corpus():
    corpus = {}
    for label, path in CORPUS:
        if not path.exists():
            raise SystemExit(f"corpus file missing: {path}")
        corpus[label] = json.loads(path.read_text(encoding="utf-8"))
    return corpus


def corpus_index(corpus: dict) -> dict:
    ids, queries, fixture_values, refs = [], [], set(), set()
    for label, catalog in corpus.items():
        for case in catalog["scenarios"]:
            ids.append((label, case["id"]))
            queries.append((label, case["id"], case["query"]))
            for fx in case.get("mcp_fixtures", []):
                fixture_values.add((label, case["id"], "result",
                                    json.dumps(fx["result"], ensure_ascii=False, sort_keys=True)))
            spread(case.get("expected", {}).get("evidence_contract", {}).get("required_refs", []),
                   refs)
            for fx in case.get("mcp_fixtures", []):
                value = fx.get("result", {}).get("evidence_refs")
                if isinstance(value, list):
                    spread(value, refs)
    return {"ids": ids, "queries": queries, "fixture_values": fixture_values, "refs": refs}


def spread(values, target):
    for v in values or []:
        if isinstance(v, str):
            target.add(v)


def case_refs_of(case: dict) -> set[str]:
    refs: set[str] = set()
    spread(case.get("expected", {}).get("evidence_contract", {}).get("required_refs", []), refs)
    for fx in case.get("mcp_fixtures", []):
        value = fx.get("result", {}).get("evidence_refs")
        if isinstance(value, list):
            spread(value, refs)
    return refs


def case_fixture_values(case: dict) -> set[str]:
    values = set()
    for fx in case.get("mcp_fixtures", []):
        values.add(("result", json.dumps(fx["result"], ensure_ascii=False, sort_keys=True)))
    return values


def case_fixture_values(case: dict) -> set[tuple[str, str]]:
    values: set[tuple[str, str]] = set()
    for fx in case.get("mcp_fixtures", []):
        values.add(("result", json.dumps(fx["result"], ensure_ascii=False, sort_keys=True)))
    return values


def replay_route(case_obj, route_spec: dict) -> dict | None:
    """Deterministically replay a design route through the production FixtureMCP.

    Routes with ``replay: false`` (pure policy/behavior routes with no fixtures)
    are always None here and skipped in S2.
    """
    if route_spec.get("replay") is False:
        return None
    fixture = FixtureMCP(case_obj.mcp_fixtures)
    steps = []
    refs: list[str] = []
    matched_tools: set[str] = set()
    for index, step in enumerate(route_spec["steps"], start=1):
        result = fixture(step["tool_name"], dict(step["arguments"]))
        payload = result.result or {}
        if payload.get("error_code") == UNMATCHED_CODE:
            return {"ok": False, "step": index, "why": f"fixture_unmatched:{result.result.get('fixture_mismatch_reason')}",
                    "steps": steps}
        refs.extend(str(r) for r in (payload.get("evidence_refs") or []) if isinstance(r, str))
        matched_tools.add(result.tool_name)
        steps.append({"index": index, "tool_name": result.tool_name, "status": result.status,
                      "evidence_refs": payload.get("evidence_refs") or []})
    leftovers = len(fixture._remaining)
    return {"ok": True, "steps": steps, "evidence_refs": refs,
            "matched_tools": sorted(matched_tools), "consumed": len(case_obj.mcp_fixtures) - leftovers}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", required=True, help="batch stem, e.g. dev-s01-batch01")
    parser.add_argument("--out", default=str(SCALE / "quality_check_report.json"))
    args = parser.parse_args()

    pending_path = SCALE / "batches" / f"{args.batch}.pending.json"
    routes_path = SCALE / "batches" / f"{args.batch}.routes.json"
    coverage_path = SCALE / "coverage_plan.json"
    catalog_bytes = pending_path.read_bytes()
    batch = json.loads(catalog_bytes.decode("utf-8"))
    routes_doc = json.loads(routes_path.read_text(encoding="utf-8"))
    reported_batch_sha = routes_doc["source_catalog"]["sha256"]
    actual_batch_sha = sha_bytes(catalog_bytes)
    known_tools = {tool.name: tool for tool in list_mcp_tools()}

    checks: dict[str, dict] = {}

    # --- S0 ordering/integrity ------------------------------------------------
    checks["batch_integrity"] = {
        "reported_sha256": reported_batch_sha, "actual_sha256": actual_batch_sha,
        "pass": reported_batch_sha == actual_batch_sha,
    }

    # --- S1 schema ------------------------------------------------------------
    try:
        cat = load_catalog(pending_path, known_tools=known_tools)
        checks["s1_production_schema"] = {"pass": True, "cases": len(cat.cases)}
        cases = {c.id: c for c in cat.cases}
    except Exception as exc:  # noqa: BLE001 - record, then fail the gate below
        checks["s1_production_schema"] = {"pass": False, "error": f"{type(exc).__name__}: {exc}"}
        cases = {}

    # --- S3 digest binding + identity ----------------------------------------
    digest_ok = True
    for meta in routes_doc["cases"]:
        case = next(c for c in batch["scenarios"] if c["id"] == meta["case_id"])
        rec = canonical_case_sha(case)
        if rec != meta["case_content_sha256"]:
            digest_ok = False
    checks["s3_content_digest_binding"] = {"pass": digest_ok}
    id_rev = {m["case_id"]: m["case_revision"] for m in routes_doc["cases"]}
    checks["s3_spec_version_current"] = {
        "pass": all(m["spec_version"] == SPEC_VERSION for m in routes_doc["cases"]),
        "spec_version": SPEC_VERSION,
    }

    # --- S2 route replay ------------------------------------------------------
    replay_results = {}
    replay_ok = True
    for site in (routes_doc["cases"] if cases else []):
        case_obj = cases[site["case_id"]]
        for route_spec in site["routes"]:
            if route_spec.get("replay") is False:
                replay_results[f"{site['case_id']}::{route_spec['route_name']}"] = {
                    "pass": True, "skipped": True,
                    "why": route_spec.get("why", "policy/gateway route; production behavior, not fixture replay"),
                }
                continue
            runs = [replay_route(case_obj, route_spec) for _ in range(2)]
            first, second = runs[0], runs[1]
            required_refs = set(case_obj.expected.required_refs)
            collected = set(first.get("evidence_refs", [])) if first["ok"] else set()
            ok = (first["ok"] and second == first
                  and required_refs <= collected
                  and set(case_obj.expected.required_tools) <= set(first.get("matched_tools", [])))
            if not ok:
                replay_ok = False
            replay_results[f"{site['case_id']}::{route_spec['route_name']}"] = {
                "pass": ok,
                "steps": first.get("steps"),
                "evidence_refs": sorted(collected),
                "required_refs": sorted(required_refs),
                "consumed_fixtures_of_declared": first.get("consumed"),
                "deterministic_replays_identical": first == second,
                "error": None if ok else (first.get("why") or "requirement_not_covered"),
            }
    checks["s2_route_replay_determinism"] = {"pass": replay_ok, "routes": replay_results}

    # --- S4/S5 overlap vs corpus ---------------------------------------------
    corpus = load_corpus()
    idx = corpus_index(corpus)
    body_ids = {cid for _, cid in idx["ids"]}
    per_case = {}
    overlap_ok = True
    dup_ok = True
    for case in batch["scenarios"]:
        case_id = case["id"]
        q = case["query"]
        refs = case_refs_of(case)
        fvals = case_fixture_values(case)
        id_conflict = case_id in body_ids and next(
            (label for label, other in idx["ids"] if other == case_id), None)
        exact_ref_hits = sorted(r for r in refs if r in idx["refs"])
        corpus_results = {json_str for _, _, _, json_str in idx["fixture_values"]}
        exact_fixture_hits = sorted("result" for kind, json_str in fvals
                                    if kind == "result" and json_str in corpus_results)
        best = ("", 0.0)
        for _, other_id, other_q in idx["queries"]:
            ratio = difflib.SequenceMatcher(None, q.casefold(), other_q.casefold()).ratio()
            if ratio > best[1]:
                best = (other_id, ratio)
        exact_dup = bool(exact_ref_hits) or bool(exact_fixture_hits) or id_conflict is not None
        hard_dup = exact_dup or best[1] >= DUP_RATIO_FAIL
        overlap_ok = overlap_ok and id_conflict is None and not exact_ref_hits and not exact_fixture_hits
        dup_ok = dup_ok and not hard_dup
        per_case[case_id] = {
            "id_conflict_with": id_conflict,
            "exact_evidence_ref_shared": exact_ref_hits,
            "exact_fixture_result_shared": exact_fixture_hits,
            "nearest_query_similarity": {"case_id": best[0], "ratio": round(best[1], 4),
                                         "note": "triage only; not proof of semantic independence"},
            "duplicate_triage_pass": not hard_dup,
        }
    checks["s4_holdout_isolation"] = {"pass": overlap_ok, "per_case": per_case}
    checks["s5_duplicate_triage"] = {"pass": dup_ok, "threshold_ratio": DUP_RATIO_FAIL,
                                     "per_case": {k: v["duplicate_triage_pass"] for k, v in per_case.items()}}

    # --- S6 quota accounting --------------------------------------------------
    coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
    dev_quota = {row["primary_category"]: row["development_total"]
                 for row in coverage["rows"] if row["primary_category"] != "__total__"}
    have: dict[str, int] = {}
    for case in batch["scenarios"]:
        tag = next(t.split("=", 1)[1] for t in case["case_tags"] if t.startswith("primary_category="))
        have[tag] = have.get(tag, 0) + 1
    quota_rows = []
    quota_ok = True
    for lane in dev_quota:
        remaining = dev_quota[lane] - have.get(lane, 0)
        if remaining < 0:
            quota_ok = False
        quota_rows.append({"primary_category": lane, "dev_quota": dev_quota[lane],
                           "batch01_new": have.get(lane, 0), "remaining_after_batch": remaining})
    checks["s6_quota_accounting"] = {"pass": quota_ok, "dev_target": coverage["totals"]["development"],
                                     "rows": quota_rows}

    # --- S7 spec dimension coverage ------------------------------------------
    needed = coverage["p2_scale_dimensions"]
    seen: set[str] = set()
    for case in batch["scenarios"]:
        seen.update(t[len("spec:"):] for t in case["case_tags"] if t.startswith("spec:"))
    missing = [d for d in needed if d not in seen]
    checks["s7_spec_dimension_coverage"] = {"pass": not missing, "covered": sorted(seen),
                                            "missing_in_batch": missing}

    # --- G counters ------------------------------------------------------------
    corpus_hashes = {label: {"path": str(path), "sha256": sha_bytes(path.read_bytes())}
                     for label, path in CORPUS}
    counters = {
        "development_candidates_total": 30 + len(batch["scenarios"]),
        "development_original_candidates_kept": 30,
        "development_new_candidates_in_batch": len(batch["scenarios"]),
        "holdout_formal_candidates": 0,
        "holdout_pilot_exposed_retired": 10,
        "quality_check_passed": 0,  # filled after checks below
        "human_signed_off": 0,      # must remain 0 until real human review
        "official_gold_approved": 0,  # unchanged: release gate still unsatisfied
    }
    gate_ok = all(v.get("pass") for v in checks.values())
    counters["quality_check_passed"] = len(batch["scenarios"]) if gate_ok else 0

    report = {
        "report_schema": "p2-scale-01.quality_check.v1",
        "checked_at_utc": now_utc(),
        "batch": args.batch,
        "batch_catalog_sha256": actual_batch_sha,
        "spec_version": SPEC_VERSION,
        "checks": checks,
        "counters": counters,
        "corpus_integrity": corpus_hashes,
        "gate": "PASS" if gate_ok else "FAIL",
        "note": ("Quality check covers schema integrity, deterministic fixture replay of design "
                 "routes, digest binding, isolation and duplicate triage, quota accounting and "
                 "spec-dimension coverage. It does NOT and cannot substitute human semantic "
                 "review, official approval, or any model run."),
    }
    out_path = Path(args.out)
    text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    out_path.write_text(text, encoding="utf-8", newline="\n")
    print(f"gate={report['gate']} -> {out_path}")
    for name, value in checks.items():
        print(f"  {name}: {'PASS' if value.get('pass') else 'FAIL'}")
    return 0 if gate_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
