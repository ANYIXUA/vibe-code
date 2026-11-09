"""P2-Flow-02: lock the frozen development catalog and the natural-Agent case set.

The repository default fixture (`tests/fixtures/agent_e2e_cases.v1.json`) still
carries `e2e-008/010/029`, while the frozen candidate revision that produced the
P2-Flow-01 baseline replaced them with `e2e-031/032/033`. Running the CLI with its
default catalog would therefore evaluate the wrong three cases.

This script resolves the drift without touching either file:

* it never writes to `tests/fixtures/` or to any `reports/p2-gold-*` /
  `reports/p2-flow-01` artifact;
* it verifies the frozen candidate sources and the P2-Flow-01 merged catalog
  against the P2-Gold-06 rubric snapshot, case by case;
* it writes one new read-only catalog projection for the natural-Agent lane
  (28 cases: the frozen 30 minus the two scripted-gateway probes) plus a lock
  manifest recording every hash and the explicit case set.

Exit code is non-zero if any check fails; nothing is written in that case.
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT = Path(__file__).resolve().parent / "lock"

SNAPSHOT = ROOT / "reports/p2-gold-06/pending-rubric.snapshot.json"
SNAPSHOT_SHA = ROOT / "reports/p2-gold-06/pending-rubric.snapshot.sha256"
BASE_CATALOG = ROOT / "reports/p2-flow-01/baseline/catalog.development.p2-gold-06-r1.json"
BASE_CATALOG_SHA = "573998c8f88b6ed9436b62022af5ac27da20659895f469fd602b0542462ff5fb"
DEFAULT_CATALOG = ROOT / "tests/fixtures/agent_e2e_cases.v1.json"
DEFAULT_CATALOG_SHA = "9fe5bf7bf63200eba489e480d86023973770c3a7f23618df811e76ab15e4662a"
CATALOG_FILES = (
    ("batch01", Path("tests/fixtures/agent_e2e_candidates/p2_gold_02_batch01.pending.json")),
    ("batch02", Path("tests/fixtures/agent_e2e_candidates/p2_gold_02_batch02.pending.json")),
)

EXPECTED_TOTAL = 30
EXPECTED_NATURAL = 28
# The three cases that exist only in the pre-revision default fixture.
DRIFT_DEFAULT_ONLY = {"e2e-008", "e2e-010", "e2e-029"}
# The three frozen replacements that exist only in the candidate revision.
DRIFT_FROZEN_ONLY = {"e2e-031", "e2e-032", "e2e-033"}
# Scripted gateway probes: no natural Agent trace, never part of this denominator.
SCRIPTED_LANE = {"e2e-019", "e2e-020"}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def case_content_sha(case: dict) -> str:
    projected = {key: value for key, value in case.items() if key not in {"source", "review_status"}}
    return hashlib.sha256(canonical(projected).encode("utf-8")).hexdigest()


def fixture_sha(case: dict) -> str:
    return hashlib.sha256(canonical(case["mcp_fixtures"]).encode("utf-8")).hexdigest()


def read_expected_snapshot_sha() -> str:
    text = SNAPSHOT_SHA.read_text(encoding="utf-8").strip()
    return text.split()[0]


def main() -> int:
    from app.evals.agent_e2e_schema import SCHEMA_VERSION, SCORER_VERSION, load_catalog

    checks: list[dict[str, object]] = []
    failures: list[str] = []

    def check(name: str, ok: bool, **details: object) -> None:
        checks.append({"check": name, "ok": bool(ok), **details})
        if not ok:
            failures.append(name)

    if OUT.exists():
        print(f"refusing to overwrite existing lock directory: {OUT}", file=sys.stderr)
        return 2

    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    snapshot_records = {record["case_id"]: record for record in snapshot["records"]}
    snapshot_sources = {source["batch"]: source for source in snapshot["sources"]}

    snapshot_digest = sha256(SNAPSHOT)
    check("snapshot_sha256_matches_sidecar", snapshot_digest == read_expected_snapshot_sha(),
          observed=snapshot_digest, sidecar=read_expected_snapshot_sha())

    # 1. Frozen candidate sources: byte identity with the P2-Gold-06 snapshot.
    for batch, rel in CATALOG_FILES:
        digest = sha256(ROOT / rel)
        expected = snapshot_sources[int(batch[-2:])]["catalog_raw_sha256"]
        check(f"source_{batch}_sha256", digest == expected,
              path=rel.as_posix(), observed=digest, expected=expected)

    # 2. P2-Flow-01 merged catalog: same bytes that produced the baseline.
    base_digest = sha256(BASE_CATALOG)
    check("p2_flow_01_catalog_sha256", base_digest == BASE_CATALOG_SHA,
          path=BASE_CATALOG.relative_to(ROOT).as_posix(), observed=base_digest, expected=BASE_CATALOG_SHA)

    base = json.loads(BASE_CATALOG.read_text(encoding="utf-8"))
    scenarios: list[dict] = base["scenarios"]
    ids = [case["id"] for case in scenarios]

    check("catalog_case_count", len(scenarios) == EXPECTED_TOTAL, observed=len(scenarios), expected=EXPECTED_TOTAL)
    check("catalog_case_ids_unique", len(set(ids)) == len(ids))
    check("drift_default_only_absent", not (DRIFT_DEFAULT_ONLY & set(ids)),
          found=sorted(DRIFT_DEFAULT_ONLY & set(ids)))
    check("drift_frozen_only_present", DRIFT_FROZEN_ONLY <= set(ids),
          missing=sorted(DRIFT_FROZEN_ONLY - set(ids)))

    # 3. Per-case rubric identity: content and fixture bytes match the snapshot.
    per_case: list[dict] = []
    for case in scenarios:
        record = snapshot_records.get(case["id"])
        content = case_content_sha(case)
        fixture = fixture_sha(case)
        verified = bool(record and content == record["case_content_sha256"]
                        and fixture == record["fixture_sha256"])
        per_case.append({
            "case_id": case["id"],
            "review_status": case["review_status"],
            "case_content_sha256": content,
            "fixture_sha256": fixture,
            "snapshot_case_content_sha256": record["case_content_sha256"] if record else None,
            "snapshot_fixture_sha256": record["fixture_sha256"] if record else None,
            "verified": verified,
        })
        if not verified:
            failures.append(f"case_identity:{case['id']}")
    verified_cases = sum(item["verified"] for item in per_case)
    checks.append({"check": "case_content_and_fixture_identity", "ok": verified_cases == len(scenarios),
                   "verified": f"{verified_cases}/{len(scenarios)}"})

    # 4. Explicit natural-Agent case set (frozen order preserved).
    natural = [case for case in scenarios if case["id"] not in SCRIPTED_LANE]
    natural_ids = [case["id"] for case in natural]
    check("natural_case_count", len(natural) == EXPECTED_NATURAL,
          observed=len(natural), expected=EXPECTED_NATURAL)
    check("natural_ids_unique", len(set(natural_ids)) == len(natural_ids))
    check("scripted_lane_excluded", not (SCRIPTED_LANE & set(natural_ids)))
    check("natural_ids_cover_frozen_set", set(natural_ids) == set(ids) - SCRIPTED_LANE)

    # 5. Document the drift on the repository default without modifying it.
    default_digest = sha256(DEFAULT_CATALOG)
    default_ids = [case["id"] for case in json.loads(DEFAULT_CATALOG.read_text(encoding="utf-8"))["scenarios"]]
    check("default_catalog_sha256", default_digest == DEFAULT_CATALOG_SHA,
          path=DEFAULT_CATALOG.relative_to(ROOT).as_posix(), observed=default_digest, expected=DEFAULT_CATALOG_SHA)
    check("default_fixture_is_the_drifted_version",
          DRIFT_DEFAULT_ONLY <= set(default_ids) and not (DRIFT_FROZEN_ONLY & set(default_ids)),
          default_only_present=sorted(DRIFT_DEFAULT_ONLY & set(default_ids)),
          frozen_only_present=sorted(DRIFT_FROZEN_ONLY & set(default_ids)))

    if failures:
        print(json.dumps({"status": "FAILED", "failures": failures, "checks": checks},
                         ensure_ascii=False, indent=2))
        return 1

    # 6. Write the new projections, then load them back through the real loader.
    OUT.mkdir(parents=True)
    natural_path = OUT / "catalog.natural28.p2-gold-06-r1.json"
    natural_path.write_text(json.dumps({"schema": SCHEMA_VERSION, "scenarios": natural},
                                       ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    catalog = load_catalog(natural_path)
    loaded_ids = [case.id for case in catalog.cases]
    check("locked_catalog_loads", len(catalog.cases) == EXPECTED_NATURAL, observed=len(catalog.cases))
    check("locked_catalog_case_order", loaded_ids == natural_ids)
    if failures:
        print(json.dumps({"status": "FAILED", "failures": failures, "checks": checks},
                         ensure_ascii=False, indent=2))
        return 1

    lock = {
        "kind": "p2-flow-02.catalog-lock",
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "purpose": ("Explicitly pin the frozen development version and the natural-Agent case set "
                    "so the evaluation entry point cannot fall back to the drifted default catalog."),
        "schema_version": SCHEMA_VERSION,
        "scorer_version": SCORER_VERSION,
        "drift": {
            "problem": "default fixture uses e2e-008/010/029; frozen candidate uses e2e-031/032/033",
            "resolution": "explicit --catalog pointing at this locked projection; neither file modified",
            "default_catalog": {
                "path": DEFAULT_CATALOG.relative_to(ROOT).as_posix(),
                "sha256": default_digest,
                "case_ids": default_ids,
                "drifted_cases_present": sorted(DRIFT_DEFAULT_ONLY & set(default_ids)),
                "frozen_cases_missing": sorted(DRIFT_FROZEN_ONLY - set(default_ids)),
                "used_for_evaluation": False,
            },
            "frozen_catalog": {
                "source": "P2-Flow-01 merged projection of the two frozen candidate batches",
                "path": BASE_CATALOG.relative_to(ROOT).as_posix(),
                "sha256": base_digest,
                "case_count": len(scenarios),
                "case_ids": ids,
                "drifted_cases_absent": sorted(DRIFT_DEFAULT_ONLY - set(ids)),
                "frozen_cases_present": sorted(DRIFT_FROZEN_ONLY & set(ids)),
            },
        },
        "rubric_snapshot": {
            "path": SNAPSHOT.relative_to(ROOT).as_posix(),
            "sha256": snapshot_digest,
            "verified_cases": f"{verified_cases}/{len(scenarios)}",
            "source_catalogs": [
                {"batch": batch, "path": rel.as_posix(), "sha256": sha256(ROOT / rel),
                 "snapshot_expected": snapshot_sources[int(batch[-2:])]["catalog_raw_sha256"]}
                for batch, rel in CATALOG_FILES
            ],
        },
        "case_set": {
            "lane": "natural_agent",
            "count": len(natural),
            "case_ids": natural_ids,
            "excluded_scripted_lane": sorted(SCRIPTED_LANE),
            "exclusion_reason": "scripted gateway probes have no natural Agent trace and never enter this denominator",
            "split": sorted({record["split"] for record in snapshot["records"]}),
            "review_status": sorted({case["review_status"] for case in natural}),
        },
        "locked_catalog": {
            "path": natural_path.relative_to(ROOT).as_posix(),
            "sha256": sha256(natural_path),
            "case_count": len(catalog.cases),
            "load_verified": True,
        },
        "cases": per_case,
        "checks": checks,
        "status": "LOCKED",
        "frozen_inputs_modified": False,
        "eligible_for_official_metrics": False,
        "official_metrics_reason": "0 approved cases; pending_review development cases only",
    }
    lock_path = OUT / "catalog.lock.json"
    lock_path.write_text(json.dumps(lock, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({
        "status": "LOCKED",
        "locked_catalog": lock["locked_catalog"],
        "cases": len(natural),
        "lock": lock_path.relative_to(ROOT).as_posix(),
        "checks_passed": len(checks),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
