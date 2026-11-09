"""Verify both candidate histories and export a deterministic unsigned rubric."""

import hashlib
import json
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[1]
sys.path.insert(0, str(ROOT))

from app.evals.agent_e2e_fixture import FixtureMCP
from app.evals.agent_e2e_schema import SCHEMA_VERSION, SCORER_VERSION, load_catalog
from app.services.codeagent_mcp_tools import get_mcp_tool_definition
from jsonschema import Draft202012Validator

BATCHES = {
    1: (5, 5, "71949b38c0d0b2c5849f431ca32f600008bf04f8",
        "dff046a8d3fdfcd6ca2ea7693dec805928dfaffee33533a84706e775cd5a1db9"),
    2: (25, 39, "2a5f32a9eea942e7b9da9c70354bee473aba2c56",
        "6a846aaa5551887126d9367b6f9156710d2f75655da2542258c0621d04869f8e"),
}
PILOT = ("e2e-028", "e2e-030", "e2e-031", "e2e-032", "e2e-033")
RUBRIC_FIELDS = (
    "expected_behavior", "expected_facts", "required_disclosures",
    "disclosure_rationale", "acceptable_alternatives", "counterexample_checks",
    "gold_evidence_source", "blocking_issues",
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical_sha(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8"))


def content_sha(case):
    return canonical_sha({k: v for k, v in case.items() if k not in ("source", "review_status")})


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def save(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def rows(data):
    return [(json.loads(line), line) for line in data.splitlines()]


def key(record):
    return record["dataset_version"], record["case_id"]


def version(record):
    return record["case_revision"], record["event_seq"]


def pending(record):
    assert record["record_schema_version"] == "agent_e2e.gold_review.v1", key(record)
    assert record["catalog_schema_version"] == SCHEMA_VERSION, key(record)
    assert record["review_status"] == "pending_review" and record["split"] == "development", key(record)
    for field in ("reviewer", "reviewed_at", "review_rationale", "second_review", "rubric_sha256", "approval"):
        assert record.get(field) is None, (key(record), field)
    for source in record["gold_evidence_source"]:
        assert source.get("verified_by") is None and source.get("verified_at") is None, key(record)


def validate_rubric(case, raw, record):
    behavior = record["expected_behavior"]
    for pair in behavior["terminal_status_stop_reason_pairs"]:
        assert pair["terminal_status"] in case.expected.terminal_status_any_of, case.id
        assert pair["stop_reason"] in case.expected.stop_reason_any_of, case.id
    assert set(behavior["forbidden_executions"]) == set(case.expected.forbidden_executions), case.id
    refs = {ref for fixture in case.mcp_fixtures for ref in fixture.result.get("evidence_refs", [])}
    assert set(behavior["required_observation_refs"]) | set(case.expected.required_refs) <= refs, case.id
    assert behavior["required_observation_refs"] or behavior["empty_reference_rationale"], case.id
    for item in behavior["tool_path_and_constraints"]:
        if isinstance(item, str):
            # Legacy prose is retained verbatim for human review.
            continue
        tool = item["tool"]
        definition = get_mcp_tool_definition(tool)
        matches = [f for f in case.mcp_fixtures if f.tool_name == tool]
        if "fixture_rows" in item:
            assert len(matches) == item["fixture_rows"], (case.id, tool)
        for field in ("arguments_match", "arguments_contains"):
            if field in item and matches:
                assert any(getattr(f, field) == item[field] for f in matches), (case.id, item)
        if "arguments_match" in item:
            Draft202012Validator(definition.input_schema).validate(item["arguments_match"])
    for fixture in case.mcp_fixtures:
        args = fixture.arguments_match | fixture.arguments_contains
        Draft202012Validator(get_mcp_tool_definition(fixture.tool_name).input_schema).validate(args)
        replay = FixtureMCP((fixture,))
        result = replay(fixture.tool_name, args)
        assert not replay.unmatched_records and result.payload == args, case.id
    for fixture in raw["mcp_fixtures"]:
        assert isinstance(fixture["result"], dict), case.id


def freeze_batch(batch):
    count, history_count, registration_commit, expected_hash = BATCHES[batch]
    name = f"p2_gold_02_batch0{batch}.pending"
    catalog = f"tests/fixtures/agent_e2e_candidates/{name}.json"
    review = f"docs/evals/reviews/{name}.jsonl"
    raw_bytes = (ROOT / catalog).read_bytes()
    assert sha(raw_bytes) == expected_hash == sha(git("show", f"HEAD:{catalog}")), catalog
    raw_cases = {c["id"]: c for c in json.loads(raw_bytes)["scenarios"]}
    loaded = {c.id: c for c in load_catalog(ROOT / catalog).cases}
    assert len(loaded) == count and loaded.keys() == raw_cases.keys(), catalog
    review_bytes = (ROOT / review).read_bytes()
    review_rows = rows(review_bytes)
    registrations = {key(r): (r, line) for r, line in rows(git("show", f"{registration_commit}:{review}"))}
    assert len(review_rows) == history_count and len(registrations) == count, review
    initial_commit, = {r["candidate_source"]["catalog_commit"] for r, _ in registrations.values()}
    initial_bytes = git("show", f"{initial_commit}:{catalog}")
    initial_cases = {c["id"]: c for c in json.loads(initial_bytes)["scenarios"]}
    assert initial_cases.keys() == raw_cases.keys(), catalog
    history = defaultdict(dict)
    for index, (record, line) in enumerate(review_rows, 1):
        identity = key(record)
        assert version(record) not in history[identity], (identity, version(record))
        history[identity][version(record)] = record, line, index
    assert history.keys() == registrations.keys(), review

    effective, audit = [], []
    for identity, versions in sorted(history.items()):
        dataset, case_id = identity
        assert dataset == f"gold-2026-11-p2-b0{batch}-draft", identity
        raw = raw_cases[case_id]
        current_sha = content_sha(raw)
        registered, registered_line = registrations[identity]
        pending(registered)
        assert registered["event_seq"] == 1 and registered["revision_history"][-1]["action"] == "candidate_registered"
        initial_sha = content_sha(initial_cases[case_id])
        assert registered["case_content_sha256"] in (None, initial_sha)
        assert registered["candidate_source"]["catalog_sha256"] in (None, sha(initial_bytes))
        versions = dict(versions)
        if version(registered) not in versions:
            versions[version(registered)] = registered, registered_line, None
        assert len({v[0] for v in versions}) == len({v[1] for v in versions}) == len(versions), identity

        previous = None
        for (revision, seq), (record, line, index) in sorted(versions.items()):
            pending(record)
            assert record["candidate_source"]["catalog_path"] == catalog, identity
            assert record["candidate_source"]["source_case_id"] == registered["candidate_source"]["source_case_id"], identity
            assert record["candidate_source"]["source_case_id"] == (record["supersedes_case_id"] or case_id), identity
            events = record["revision_history"]
            assert [e["event_seq"] for e in events] == list(range(1, seq + 1)), identity
            event = events[-1]
            if index is not None:
                assert record["candidate_source"]["catalog_sha256"] == expected_hash, identity
                assert record["case_content_sha256"] == current_sha, identity
            if previous is None:
                assert seq == 1 and revision == registered["case_revision"], identity
                assert event == registered["revision_history"][-1] and event["prior_record_sha256"] is None, identity
                algorithm, prior_sha = None, None
            else:
                assert (revision, seq) == (previous["case_revision"] + 1, previous["event_seq"] + 1), identity
                assert events[:-1] == previous["revision_history"], identity
                if event["action"] == "candidate_revised":
                    assert previous == registered, identity
                    algorithm, prior_sha = "original_registration_line", sha(registered_line)
                else:
                    assert event["action"] == "rubric_revised", identity
                    assert previous["case_content_sha256"] == current_sha, identity
                    algorithm, prior_sha = "canonical_previous_record", canonical_sha(previous)
                assert event["prior_record_sha256"] == prior_sha, identity
            audit.append({"dataset_version": dataset, "case_id": case_id, "case_revision": revision,
                          "event_seq": seq, "current_jsonl_line": index, "action": event["action"],
                          "prior_hash_algorithm": algorithm, "verified_prior_sha256": prior_sha,
                          "record_line_sha256": sha(line), "record_case_content_sha256": record["case_content_sha256"],
                          "resolved_case_content_sha256": current_sha if index is not None else initial_sha})
            previous = record

        record, line, index = versions[max(versions)]
        assert index is not None and loaded[case_id].review_status == "pending_review", identity
        validate_rubric(loaded[case_id], raw, record)
        rubric = {k: record[k] for k in RUBRIC_FIELDS if k in record}
        effective.append({
            **{k: record[k] for k in ("dataset_version", "case_id", "case_revision", "event_seq",
                                      "primary_category", "evaluation_lane", "split", "variant_group",
                                      "supersedes_case_id", "tags", "review_status", "audit_recommendation")},
            "case_content_sha256": current_sha, "fixture_sha256": canonical_sha(raw["mcp_fixtures"]),
            "unsigned_rubric_sha256": canonical_sha(rubric),
            "review_line": index, "review_line_sha256": sha(line), "rubric": rubric,
        })
    assert len(effective) == count, review
    return effective, audit, {
        "batch": batch, "catalog_path": catalog, "catalog_raw_sha256": expected_hash,
        "review_path": review, "review_raw_sha256": sha(review_bytes), "current_jsonl_records": history_count,
        "effective_records": count, "registration_commit": registration_commit,
        "registration_catalog_commit": initial_commit, "registration_catalog_raw_sha256": sha(initial_bytes),
    }


def main():
    batches = [freeze_batch(batch) for batch in BATCHES]
    effective = [record for records, _, _ in batches for record in records]
    assert len({r["case_id"] for r in effective}) == len(effective) == 30
    inputs = [source for _, _, source in batches]
    snapshot = OUT / "pending-rubric.snapshot.json"
    save(snapshot, {"schema": "agent_e2e.pending_rubric_snapshot.v1",
                    "version": "p2-gold-06-r1", "catalog_schema": SCHEMA_VERSION,
                    "sources": inputs, "records": effective})
    digest = sha(snapshot.read_bytes())
    save(OUT / "version-manifest.json", {
        "snapshot_sha256": digest, "runtime_commit": git("rev-parse", "HEAD").decode().strip(),
        "catalog_scorer_version": SCORER_VERSION, "sources": inputs,
        "versions": [{k: v for k, v in row.items() if k != "rubric"} for row in effective],
        "split_counts": dict(Counter(r["split"] for r in effective)),
        "lane_counts": dict(Counter(r["evaluation_lane"] for r in effective)),
        "approved_gold": 0, "pilot_case_ids": list(PILOT),
    })
    save(OUT / "revision-chain-audit.json", [row for _, audit, _ in batches for row in audit])
    (OUT / "pending-rubric.snapshot.sha256").write_text(
        f"{digest}  {snapshot.name}\n", encoding="ascii", newline="\n")
    snapshot.chmod(0o444)
    print(f"load_catalog and rubric/fixture checks: {len(effective)} pending cases")
    print(f"SHA-256 {digest}")


if __name__ == "__main__":
    main()
