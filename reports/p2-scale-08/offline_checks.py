"""Exercise real grading with archived Development evidence and no provider I/O."""
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path
import tempfile
from unittest.mock import patch
from uuid import UUID

from sqlalchemy import event

from scale08 import (
    CONFIG, HERE, PHASE, ROOT, SCALE07, Gateway, cases_and_rules, checkpoint, effective_settings,
    file_hash, read, run_case, score_raw, validate,
)
import analysis as archive_audit
from app.evals.agent_e2e_archive import restore_trace
from app.db.models import CodeAgentTask
from app.services import codeagent_entity_memory


def verify_history():
    original = read(PHASE / "protected-history-sha256.json")
    actual = {
        path.relative_to(ROOT).as_posix(): file_hash(path)
        for scale in (5, 6, 7)
        for path in (HERE.parent / f"p2-scale-0{scale}").rglob("*") if path.is_file()
    }
    if actual != original:
        changed = sorted(path for path in original.keys() | actual.keys() if original.get(path) != actual.get(path))
        raise ValueError(f"protected history drift: {changed}")
    return len(actual)


def history_run(scale):
    return HERE.parent / f"p2-scale-0{scale}/dev-run-001-bailian"


def history_exchanges(run_dir):
    by_case = defaultdict(list)
    for path in sorted((run_dir / "http").glob("exchange-*.json")):
        row = read(path)
        row["response_complete"] = isinstance(row.get("response"), dict)
        row["known_usage"] = archive_audit.provider_tokens(row.get("response"))
        by_case[row["case_id"]].append(row)
    return by_case


def roundtrip(work, case, rule, raw, http):
    # Start with typed Runtime output. Only the archived form reaches the adapter.
    typed = restore_trace(raw["trace"])
    trace_path = work / "trace.json"
    checkpoint(trace_path, raw | {"trace": asdict(typed)})
    reloaded = read(trace_path)
    if reloaded != raw or restore_trace(reloaded["trace"]) != typed:
        raise ValueError(f"Runtime trace changed during JSON roundtrip: {case.id}")
    first = work / "score.json"
    checkpoint(first, score_raw(case, rule, reloaded, http))
    second = work / "recomputed.json"
    checkpoint(second, score_raw(case, rule, read(trace_path), http))
    if read(first) != read(second):
        raise ValueError(f"grading is not reproducible: {case.id}")
    return read(first)


def batch():
    cases, rules = cases_and_rules()
    observations = {}
    for scale in (5, 6):
        directory = history_run(scale)
        by_case = history_exchanges(directory)
        rows = []
        for ordinal, case in enumerate(cases, 1):
            trace = directory / "traces" / f"{ordinal:03}.json"
            original_path = directory / "scores" / trace.name
            previous = read(original_path)
            if previous["case_id"] != case.id:
                raise ValueError(f"historical score order drift: {original_path}")
            row = {"case_id": case.id, "historical_outcome": previous["outcome"],
                   "score_source": original_path.relative_to(ROOT).as_posix()}
            if not trace.is_file():
                row.update(status="missing_terminal_trace", historical_reason=previous["invalid_reason"])
            elif not by_case[case.id]:
                row.update(status="missing_model_evidence")
            else:
                raw = read(trace)
                if raw["trace"]["case_id"] != case.id:
                    raise ValueError(f"historical trace order drift: {trace}")
                expected_exchanges = previous["http_exchanges"]
                archived_ids = [http["exchange"] for http in by_case[case.id]]
                if expected_exchanges != archived_ids:
                    row.update(status="missing_or_unjoined_http_evidence", archived_http=archived_ids,
                               expected_http=expected_exchanges)
                    rows.append(row)
                    continue
                with tempfile.TemporaryDirectory(prefix="p2-scale08-roundtrip-") as work:
                    fresh = roundtrip(Path(work), case, rules[case.id], raw, by_case[case.id])
                row.update(status="rescored", trace_source=trace.relative_to(ROOT).as_posix(),
                           trace_sha256=file_hash(trace), fresh_outcome=fresh["outcome"],
                           historical_reason=previous["invalid_reason"], fresh_reason=fresh["invalid_reason"],
                           stop_reason=fresh["stop_reason"], verifier_rejection_codes=fresh["verifier_rejection_reason_codes"],
                           fixture_unmatched=fresh["grade"]["fixture_unmatched_calls"],
                           grade_agrees=previous["grade"] == fresh["grade"])
            rows.append(row)
        observations[f"scale-{scale:02}"] = {
            "coverage": dict(Counter(row["status"] for row in rows)),
            "rescored_outcomes": dict(Counter(row["fresh_outcome"] for row in rows if row["status"] == "rescored")),
            "grade_differences": [row["case_id"] for row in rows if row.get("grade_agrees") is False],
            "outcome_differences": [row["case_id"] for row in rows
                                    if row["status"] == "rescored" and row["historical_outcome"] != row["fresh_outcome"]],
            "cases": rows,
        }
    return observations


class ArchiveReplayGateway(Gateway):
    """Feed archived response bytes to the genuine gateway and Runtime offline."""

    def __init__(self, settings, directory, records):
        super().__init__(settings, directory, None, 30)
        self.responses = iter(records)

    async def _exchange(self, body, record):
        archived = next(self.responses, None)
        if archived is None:
            raise RuntimeError("Runtime requested a response outside the archived sequence")
        if archived.get("failure") in {"case_timeout", "request_timeout"}:
            raise TimeoutError
        record.update(status=archived["status"], response_headers=archived["response_headers"],
                      request_id=archived["request_id"])
        return archived["response_body_utf8"].encode("utf-8")


def replay(output, settings):
    cases, rules = cases_and_rules()
    case = cases[0]
    source = SCALE07 / "online/run-01"
    original = read(source / "traces/001.json")
    http = [read(path) for path in sorted((source / "http").glob("exchange-*.json"))]
    archive_audit.verify_case_trace(case.id, original, [read(p) for p in sorted((source / "events/001").glob("*.json"))], http)
    for exchange in http:
        start = source / "http-starts" / f"exchange-{exchange['exchange']:05}.json"
        archive_audit.verify_http_exchange(read(start), exchange, CONFIG)

    gateway = ArchiveReplayGateway(settings, output, http)
    # Archived Verifier claims refer to Runtime-generated tool-call IDs. Restore
    # their task UUID only in this isolated SQLite replay to keep the response bytes intact.
    first_tool = next(e for e in original["trace"]["event_records"] if e["event"] == "tool_call_started")
    task_id = str(UUID(first_tool["payload"]["tool_call_id"].split(":", 1)[0]))

    def restore_task_id(_mapper, _connection, task):
        task.id = task_id

    event.listen(CodeAgentTask, "before_insert", restore_task_id)
    try:
        with patch.object(codeagent_entity_memory, "model_call_context", wraps=codeagent_entity_memory.model_call_context) as scope:
            row, raw = run_case(case, rules[case.id], gateway, output, 1)
    finally:
        event.remove(CodeAgentTask, "before_insert", restore_task_id)
    reloaded = score_raw(case, rules[case.id], read(output / "traces/001.json"), gateway.records)
    checkpoint(output / "recomputed.json", reloaded)
    assert read(output / "scores/001.json") == read(output / "recomputed.json")
    assert len(gateway.records) == len(http) and next(gateway.responses, None) is None
    assert raw["trace"]["fixture_unmatched_records"] == original["trace"]["fixture_unmatched_records"]
    assert row["outcome"] == "Fail" and row["grade"]["fixture_unmatched_calls"] == 2
    assert row["terminal_status"] == original["trace"]["terminal_status"] == "completed"
    assert row["verifier_accepted"] is True
    stage = next(event for event in raw["trace"]["event_records"] if event["event"] == "dynamic_loop_started")
    entity_scope = scope.call_args.kwargs["deadline_seconds"]
    assert scope.call_count == 1 and 0 < gateway.records[0]["wall_limit_seconds"] <= entity_scope == 5
    assert gateway.records[0]["failure"] == "request_timeout"
    assert all(0 < r["wall_limit_seconds"] <= settings.active_model_timeout_seconds for r in gateway.records[1:])
    return {"case_id": case.id, "offline_replayed_exchanges": len(http), "outcome": row["outcome"],
            "runtime_case_seconds": stage["payload"]["deadline_seconds"], "entity_scope_seconds": entity_scope,
            "observed_http_wall_limit_seconds": [r["wall_limit_seconds"] for r in gateway.records],
            "fixture_mismatch_calls": row["grade"]["fixture_unmatched_calls"], "provider_api_requests": 0}


def main():
    static = validate()
    static_path = PHASE / "fixture-preflight.json"
    if static_path.exists():
        assert read(static_path) == static
    else:
        checkpoint(static_path, static)
    output = PHASE / "verified-runtime-replay"
    result = replay(output, effective_settings("scale08-offline-replay-no-key"))
    checkpoint(PHASE / "nested-timeout-probe.json", result)
    history = batch()
    history_path = PHASE / "historical-roundtrips.json"
    if history_path.exists():
        assert read(history_path) == history
    else:
        checkpoint(history_path, history)
    print({name: evidence["coverage"] for name, evidence in history.items()}, flush=True)
    print("protected files verified", verify_history(), flush=True)


if __name__ == "__main__":
    main()
