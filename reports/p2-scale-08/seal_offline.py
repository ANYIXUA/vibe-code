"""Derive the Scale-08 offline gate from completed evidence files."""
from pathlib import Path
import re
import tempfile

from scale08 import PHASE, SCALE07, cases_and_rules, checkpoint, file_hash, read, require
from offline_checks import roundtrip, verify_history


def main():
    cases, rules = cases_and_rules()
    case = cases[0]
    source = SCALE07 / "online/run-01"
    raw = read(source / "traces/001.json")
    http = [read(path) for path in sorted((source / "http").glob("exchange-*.json"))]
    with tempfile.TemporaryDirectory(prefix="p2-scale08-seal-") as work:
        original = roundtrip(Path(work), case, rules[case.id], raw, http)
    require(original["outcome"] == "Fail" and original["grade"]["fixture_unmatched_calls"] == 2,
            "original_archive_contract_result_changed")
    checkpoint(PHASE / "original-regrade.json", original)

    history = read(PHASE / "historical-roundtrips.json")
    static = read(PHASE / "fixture-preflight.json")
    probe = read(PHASE / "nested-timeout-probe.json")
    tests = (PHASE / "core-pytest-verified.log").read_text(encoding="utf-8")
    passed = re.search(r"(?m)^(\d+) passed in [\d.]+s(?: \([^\n]*\))?$", tests)
    failure = "AttributeError: 'dict' object has no attribute 'tool_name'"
    original_traceback = (PHASE / "original-traceback.log").read_text(encoding="utf-8")
    red = (PHASE / "regression-red.log").read_text(encoding="utf-8")
    historical_files = verify_history()
    replay = PHASE / "verified-runtime-replay"
    evidence = ("original-traceback.log", "regression-red.log", "original-regrade.json", "core-pytest-verified.log",
                "fixture-preflight.json", "nested-timeout-probe.json", "historical-roundtrips.json",
                "protected-history-sha256.json", "verified-runtime-replay/traces/001.json",
                "verified-runtime-replay/scores/001.json", "verified-runtime-replay/recomputed.json")
    checks = {
        "original_failure_reproduced": failure in original_traceback and failure in red,
        "original_archive_scored": True,
        "historical_roundtrip": (history["scale-05"]["coverage"] == {"rescored": 160}
                                and history["scale-06"]["coverage"] == {"rescored": 159, "missing_terminal_trace": 1}
                                and all(not row["grade_differences"] and not row["outcome_differences"] for row in history.values())),
        "runtime_roundtrip": (read(replay / "scores/001.json") == read(replay / "recomputed.json")
                              and probe["provider_api_requests"] == 0 and probe["offline_replayed_exchanges"] == len(http)),
        "verifier_regression": passed is not None and int(passed[1]) >= 268,
        "fixture_preflight": static["status"] == "passed" and static["case_count"] == 160
                             and static["covered_paths"] == static["required_paths"] == 443,
        "timeouts_observed": probe["entity_scope_seconds"] == 5 and probe["runtime_case_seconds"] == 90
                             and max(probe["observed_http_wall_limit_seconds"]) <= 40,
        "core_pytest": passed is not None and int(passed[1]) >= 268,
        "protected_history": historical_files > 0,
    }
    require(all(checks.values()), f"offline gate failed: {[name for name, ok in checks.items() if not ok]}")
    checkpoint(PHASE / "acceptance.json", {
        "status": "accepted", "model_api_requests": 0, "checks": checks, "pytest_passed": int(passed[1]),
        "fixture_paths": static["required_paths"], "historical_files_verified": historical_files,
        "evidence": {name: file_hash(PHASE / name) for name in evidence},
    })
    print(f"offline gate accepted: {passed[1]} tests, {historical_files} protected files", flush=True)


if __name__ == "__main__":
    main()
