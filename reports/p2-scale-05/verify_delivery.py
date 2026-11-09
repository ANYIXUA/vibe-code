"""Verify delivery checksums, frozen inputs, and run coverage against raw artifacts."""
import json
from hashlib import sha256
import sys

from recompute import HERE, ROOT, read, recompute, write_manifest


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def verify():
    full = HERE / "dev-run-001-bailian"
    preflight = HERE / "online-preflight-v3"
    lock = read(full / "execution-lock.json")
    assert lock == read(preflight / "execution-lock.json")
    assert read(full / "model-config.json") == read(preflight / "model-config.json")
    assert all(digest(ROOT / path) == expected for path, expected in lock.items())
    assert read(preflight / "summary.json")["status"] == "passed"
    assert all(all(checks.values()) for checks in read(preflight / "summary.json")["gates"].values())
    assert len(read(preflight / "summary.json")["gates"]) == 5
    registered = read(full / "registration.json")["planned_case_ids"]
    v4 = ROOT / "reports/p2-scale-04/dataset-v4"
    assert registered == [case["id"] for case in read(v4 / "catalog.pending.json")["scenarios"]]
    assert len(set(registered)) == 160 and all(cid.startswith("dev-") for cid in registered)
    assert digest(v4 / "catalog.pending.json") == read(v4 / "summary.json")["catalog_sha256"]
    assert digest(v4 / "protocol.json") == read(v4 / "summary.json")["protocol_sha256"]
    actual = recompute(full)
    recorded = read(HERE / (full.name + "-metrics.json"))
    assert actual == recorded
    run = read(full / "summary.json")
    assert run["not_run"] == actual["not_run"]
    assert run["metrics"]["total_run"] == actual["observed"]["outcome_rows"]
    assert all(run["metrics"][status] == actual[status] for status in ("Pass", "Fail", "Invalid"))
    assert run["metrics"]["api_requests"] == actual["http"]["attempts"]
    assert run["metrics"]["input_tokens"] == actual["tokens"]["input"]
    assert run["metrics"]["output_tokens"] == actual["tokens"]["output"]
    assert run["budget_guard_consumed_cny"] + run["budget"]["preflight_guard_cny"] <= 30
    config = read(full / "model-config.json")
    for directory in (preflight, full):
        by_case = {}
        for expected, path in enumerate(sorted((directory / "http").glob("exchange-*.json")), 1):
            raw = read(path)
            assert raw["exchange"] == expected
            assert raw["endpoint"] == config["endpoint"] and raw["request"]["model"] == config["model"]
            assert raw["request"]["enable_thinking"] == config["enable_thinking"]
            assert raw["request"]["stream"] == config["stream"]
            assert raw["request"]["max_tokens"] <= config["max_output_tokens"]
            by_case.setdefault(raw["case_id"], []).append(expected)
        for path in (directory / "scores").glob("*.json"):
            score = read(path)
            if "http_exchanges" in score:
                assert score["http_exchanges"] == by_case.get(score["case_id"], [])
    entries = (HERE / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert len(entries) == len({line.split("  ", 1)[1] for line in entries})
    for entry in entries:
        expected, path = entry.split("  ", 1)
        assert digest(HERE / path) == expected, path
    files = {p.relative_to(HERE).as_posix() for p in HERE.rglob("*")
             if p.is_file() and "__pycache__" not in p.parts and p.name != "SHA256SUMS"}
    assert files == {line.split("  ", 1)[1] for line in entries}
    print(json.dumps({"frozen_files_verified": len(lock), "sha256_entries_verified": len(entries),
                      "started": actual["observed"]["outcome_rows"], "not_run": actual["not_run"],
                      "pinned_real_responses": actual["observed"]["real_responses"],
                      "outcomes": {label: actual[label] for label in ("Pass", "Fail", "Invalid")}}, indent=2))


if __name__ == "__main__":
    if sys.argv[1:] == ["--write-manifest"]:
        write_manifest()
    verify()
