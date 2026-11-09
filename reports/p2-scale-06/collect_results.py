"""Recompute diagnostic results from raw HTTP, case scores and Runtime events."""
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
from collections import defaultdict
from math import ceil
import argparse
import json

from inspect_history import BASELINE, HERE, ROOT, PREVIOUS, TOOLS, V4, evidence, file_hash, load_catalog, read, rows, save, rejected_answers
from recompute import recompute
from preflight import verify_file
from contract import load_rules
from protocol import digest, score
from app.evals.agent_e2e_fixture import FixtureUnmatchedRecord
from app.evals.agent_e2e_grader import E2ETrace

HISTORY_MANIFEST = "01e1f79a71966e116ce7e509b44d5b6cc098ead984eb9891aba20db0b7579417"


def build_results():
    old = {s["case_id"]: (name, s) for name, s in rows(BASELINE / "scores")}
    attempts = sorted(p for p in HERE.glob("online-preflight-*") if (p / "registration.json").is_file())
    full = HERE / "dev-run-001-bailian"
    metrics = {"baseline": read(PREVIOUS / "dev-run-001-bailian-metrics.json"), "preflights": {}}
    for path in attempts:
        metrics["preflights"][path.name] = recompute(path)
    if (full / "registration.json").is_file():
        measured = recompute(full)
        http = [record for _, record in rows(full / "http")]
        latency = sorted(record["latency_ms"] for record in http)
        measured["http_latency_ms"]["p99"] = latency[ceil(.99 * len(latency)) - 1] if latency else None
        measured["http_finish_reasons"] = dict(Counter(
            choice.get("finish_reason", "unspecified")
            for record in http for choice in (record.get("response") or {}).get("choices", [])
        ))
        replays = Counter(
            m["scale06_replay"] for _, raw in rows(full / "traces") for m in raw["matched_fixtures"]
            if "scale06_replay" in m
        )
        measured["scale06_exact_replays"] = {"hits": replays.total(), "by_rule": replays}
        metrics["development"] = measured
    current = {s["case_id"]: (name, s) for name, s in rows(full / "scores")}
    assert set(current) <= set(old) and len(old) == 160
    interrupted = []
    for cid, (_, row) in current.items():
        if row["invalid_reason"] != "harness_interrupted":
            continue
        partial = []
        for index in row["http_exchanges"]:
            path = full / "http" / f"exchange-{index:05}.json"
            exchange = read(path)
            choices = (exchange.get("response") or {}).get("choices") or [{}]
            message = choices[0].get("message", {})
            partial.append({
                "exchange": index, "path": path.relative_to(ROOT).as_posix(), "sha256": file_hash(path),
                "native_tool_requests": message.get("tool_calls", []),
                "earlier_observations_in_provider_context": [
                    {"tool_call_id": m.get("tool_call_id"), "content": m.get("content")}
                    for m in exchange["request"]["messages"] if m.get("role") == "tool"],
            })
        interrupted.append({"case_id": cid, "exchanges": partial,
                            "scope": "partial HTTP evidence only, no Runtime terminal trace or contract grade"})
    if interrupted:
        save(HERE / "interrupted-case-evidence.json", interrupted)
    deltas = []
    for cid, (stem, before) in old.items():
        now, after = current.get(cid, (None, {}))
        deltas.append({"case_id": cid, "before": before["outcome"], "after": after.get("outcome", "not_run"),
                       "before_invalid": before["invalid_reason"], "after_invalid": after.get("invalid_reason"),
                       "before_stop": before["stop_reason"], "after_stop": after.get("stop_reason"),
                       "before_failures": before["grade"]["failures"], "after_failures": after.get("grade", {}).get("failures"),
                       "before_ms": before["duration_ms"], "after_ms": after.get("duration_ms"),
                       "before_unmatched": len(before["fixture_mismatch_reasons"]),
                       "after_unmatched": len(after["fixture_mismatch_reasons"]) if "grade" in after else None,
                       "evidence": {"before": (BASELINE / "scores" / f"{stem}.json").relative_to(ROOT).as_posix(),
                                    "after": (full / "scores" / f"{now}.json").relative_to(ROOT).as_posix() if now else None}})
    invalid = [r["case_id"] for r in deltas if r["before"] != r["after"] and "not_run" != r["after"]
               and "Invalid" in {r["before"], r["after"]}]
    change = {"transitions": dict(Counter(f"{r['before']}->{r['after']}" for r in deltas)),
              "new_pass": [r["case_id"] for r in deltas if r["after"] == "Pass" and r["before"] != "Pass"],
              "degraded": [r["case_id"] for r in deltas if r["before"] == "Pass" and r["after"] in {"Fail", "Invalid"}],
              "invalid_status_changed": invalid}
    save(HERE / "metrics.json", metrics)
    save(HERE / "case-deltas.json", deltas)
    save(HERE / "transitions.json", change)
    print(change)


def online_review():
    for run in sorted(HERE.glob("online-preflight-*")) + [HERE / "dev-run-001-bailian"]:
        if not (run / "summary.json").is_file():
            continue
        target = HERE / f"{run.name}-verifier-events.json"
        if target.exists():
            continue
        output = []
        for case, _, trace, _, exchanges, paths in evidence(run):
            output.extend(r | {"case_id": case.id, "evidence": paths} for r in rejected_answers(run, trace, exchanges))
        save(target, output)
        print(run.name, len(output), flush=True)


def verify_manifest(root, path):
    names = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        if name in names:
            raise ValueError(f"duplicate_manifest_path:{name}")
        verify_file(root, name, digest)
        names.add(name)
    return len(names)


def history():
    manifest = verify_file(PREVIOUS, "SHA256SUMS", HISTORY_MANIFEST)
    count = verify_manifest(PREVIOUS, manifest)
    print(f"Historical manifest verified: {count}", flush=True)
    save(HERE / "historical-integrity.json", {"verified_scale05_entries": count, "manifest_sha256": HISTORY_MANIFEST})


def verify_experiment(run, config):
    registration = read(run / "registration.json")
    planned = registration["planned_case_ids"]
    scores = rows(run / "scores")
    summary = read(run / "summary.json")
    assert config["repeat"] == registration["repeat"] == 1
    assert [r["case_id"] for _, r in scores] == planned[:len(scores)]
    assert summary["not_run"] == planned[len(scores):]
    assert summary["budget_guard_cumulative_cny"] <= config["billing_cap_cny"] <= 30
    assert summary["metrics"]["total_run"] == len(scores)
    if run.name == "dev-run-001-bailian":
        assert planned == read(BASELINE / "registration.json")["planned_case_ids"]
        before = [p for p in HERE.glob("online-preflight-*") if (p / "summary.json").is_file()]
        accepted = [p for p in before if read(p / "summary.json")["status"] == "passed"]
        assert len(accepted) == 1
        assert read(accepted[0] / "model-config.json") == config
        assert read(accepted[0] / "execution-lock.json") == read(run / "execution-lock.json")
        assert abs(sum(read(p / "summary.json")["budget_guard_consumed_cny"] for p in before) -
                   registration["budget_already_reserved_cny"]) < 1e-8
        for path in run.glob("recovery-*.json"):
            if path.name.startswith("recovery-error-"):
                continue
            recovery = read(path)
            assert recovery["config_freeze_digest"] == config["freeze_digest"]
            assert recovery["recovery_coordinator_sha256"] == file_hash(HERE / "resume_scale06.py")
    by_case = defaultdict(list)
    for index, (_, x) in enumerate(rows(run / "http"), 1):
        assert x["exchange"] == index and x["case_id"] in planned
        request = x["request"]
        assert x["endpoint"] == config["endpoint"] and request["model"] == config["model"]
        assert request["enable_thinking"] == config["enable_thinking"] and request["stream"] == config["stream"]
        assert request["max_tokens"] <= config["max_output_tokens"]
        assert not request.get("parallel_tool_calls", False)
        by_case[x["case_id"]].append(index)
    cases = {c.id: c for c in load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases}
    rules = load_rules()
    grade_replayed = 0
    for stem, row in scores:
        assert row["http_exchanges"] == by_case[row["case_id"]]
        if row.get("invalid_reason") == "harness_interrupted":
            assert row["outcome"] == "Invalid" and row["duration_ms"] is None and "grade" not in row
            assert not (run / "traces" / f"{stem}.json").exists()
            continue
        trace = read(run / "traces" / f"{stem}.json")
        assert trace["trace"]["case_id"] == row["case_id"]
        raw = trace["trace"]
        raw["fixture_unmatched_records"] = tuple(FixtureUnmatchedRecord(**r) for r in raw["fixture_unmatched_records"])
        cid = row["case_id"]
        replay_grade = score(cases[cid], rules[cid], E2ETrace(**raw),
                             harness_fault=bool(trace["fixture_contract_faults"]))
        assert digest(asdict(replay_grade)) == digest(row["grade"]), f"grade_replay_mismatch:{cid}"
        grade_replayed += 1
    return {"registered": len(planned), "score_rows": len(scores), "http_exchanges": sum(map(len, by_case.values())),
            "grade_replayed": grade_replayed,
            "budget_guard_cumulative_cny": summary["budget_guard_cumulative_cny"]}


def finalize():
    directories = [p for p in HERE.iterdir() if p.is_dir() and (p / "execution-lock.json").is_file()]
    frozen, linked = {}, {}
    for run in directories:
        lock = read(run / "execution-lock.json")
        config = read(run / "model-config.json")
        assert sha256(json.dumps(lock, sort_keys=True).encode()).hexdigest() == config["freeze_digest"]
        for name, digest in lock.items():
            verify_file(ROOT, name, digest)
        frozen[run.name] = len(lock)
        linked[run.name] = verify_experiment(run, config)
    save(HERE / "run-integrity.json", {"execution_lock_entries_verified": frozen, "linked_artifacts": linked})
    manifest = HERE / "SHA256SUMS"
    artifacts = [p for p in HERE.rglob("*") if p.is_file() and p != manifest and "__pycache__" not in p.parts]
    with manifest.open("x", encoding="utf-8", newline="\n") as stream:
        for path in sorted(artifacts):
            stream.write(f"{file_hash(path)}  {path.relative_to(HERE).as_posix()}\n")
    print(f"Scale-06 manifest verified: {verify_manifest(HERE, manifest)}")


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("action", choices=("results", "online-review", "history", "finalize"))
    action = cli.parse_args().action
    {"results": build_results, "online-review": online_review, "history": history, "finalize": finalize}[action]()

