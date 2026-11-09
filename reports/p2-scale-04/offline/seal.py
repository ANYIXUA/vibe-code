"""Seal or verify this evidence directory without altering source artifacts."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from protocol import HERE, ROOT, V4, historical_files, file_hash, read
from run_bailian import BASE, MODEL, credentials


def validate_run():
    lock = read(HERE / "online-preflight-v1/execution-lock.json")
    assert all(file_hash(ROOT / path) == expected for path, expected in lock.items())
    historical = read(V4 / "historical-input-sha256.json")
    assert historical == historical_files()
    preflight = HERE / "online-preflight-v1"
    metrics = read(preflight / "summary.json")
    files = sorted((preflight / "http").glob("exchange-*.json"))
    assert metrics["status"] == "stopped" and len(metrics["not_run"]) == 4
    assert len(files) == metrics["metrics"]["api_requests"] == 9
    assert not (HERE / "dev-run-001-bailian").exists()
    for path in files:
        record = read(path)
        assert record["status"] == 200 and record["request_id"] and record["returned_model"] == MODEL
        assert record["endpoint"] == BASE + "/chat/completions"
        assert record["usage"]["total_tokens"] == record["usage"]["prompt_tokens"] + record["usage"]["completion_tokens"]
        assert "authorization" not in record["request"]
    status = read(HERE / "run-status.json")
    assert status["development_executed"] == status["holdout_executed"] == status["formal_gold_approved"] == 0
    assert status["development_metrics"] is None and status["official_success_rate"] == "not_measured"
    return len(lock), len(historical), len(files)


def file_listing():
    return sorted(p for p in HERE.rglob("*") if p.is_file() and p.name != "SHA256SUMS"
                  and not {"__pycache__", ".pytest_cache"}.intersection(p.relative_to(HERE).parts))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--write", action="store_true")
    args = p.parse_args()
    locked, historical, exchanges = validate_run()
    listing = file_listing()
    if args.write:
        key, _, _, _ = credentials()
        assert all(key.encode() not in p.read_bytes() for p in listing), "credential found in evidence"
    entries = "".join(f"{file_hash(path)}  {path.relative_to(HERE).as_posix()}\n" for path in listing)
    manifest = HERE / "SHA256SUMS"
    if args.write:
        with manifest.open("x", encoding="utf-8", newline="\n") as out:
            out.write(entries)
    assert manifest.read_text(encoding="utf-8") == entries
    print(f"verified evidence={len(listing)} execution_lock={locked} historical={historical} http={exchanges}")


if __name__ == "__main__":
    main()
