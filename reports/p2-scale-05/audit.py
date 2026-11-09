"""Replay preserved Development evidence. No provider or Holdout execution."""
from collections import Counter
from dataclasses import asdict
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "p2-scale-04"), str(HERE.parents[1])]
from offline import verify as prior
from protocol import KB, RESEARCH, V3, V4, HISTORY, TOOLS, ProtocolFixture, file_hash, generated_key, historical_files, read, save
from app.evals.agent_e2e_fixture import FixtureMCP, FixtureUnmatchedRecord
from app.evals.agent_e2e_grader import E2ETrace
from app.evals.agent_e2e_schema import load_catalog
from app.services.codeagent_tool_claims import detect_tool_claims, parse_tool_claims, verify_tool_claims


def audit():
    old = {c.id: c for c in load_catalog(prior.RAW_OLD, known_tools=TOOLS).cases}
    new = {c.id: c for c in load_catalog(prior.RAW_NEW, known_tools=TOOLS).cases}
    rules = read(V4 / "protocol.json")
    assert set(old) == set(new) == set(rules) and len(new) == 160
    assert historical_files() == read(V4 / "historical-input-sha256.json")
    v4 = read(V4 / "summary.json")
    assert file_hash(prior.RAW_NEW) == v4["catalog_sha256"]
    assert file_hash(V4 / "protocol.json") == v4["protocol_sha256"]
    prior.load_original = old
    routes = prior.verify_routes(new, rules)
    stats, approvals, comparison = prior.historical_replay(old, new, rules)
    expected = {r["case_id"]: r["prior_matches_now_rejected"] for r in comparison
                if r["prior_matches_now_rejected"]}
    rows = []
    for run in read(HISTORY / "evaluation.json")["completed_runs"]:
        cid = run["case_id"]
        if cid not in expected:
            continue
        raw = read(HISTORY / run["trace"])
        raw["fixture_unmatched_records"] = tuple(FixtureUnmatchedRecord(**r) for r in raw["fixture_unmatched_records"])
        before, after = FixtureMCP(old[cid].mcp_fixtures), ProtocolFixture(new[cid], rules[cid])
        for index, (tool, args) in enumerate(prior.invocation_inputs(E2ETrace(**raw)), 1):
            consumed = sorted(after.consumed)
            old_result, new_result = before(tool, args), after(tool, args)
            if index not in expected[cid]:
                continue
            assert old_result.result.get("error_code") != "EVAL_FIXTURE_UNMATCHED"
            assert new_result.result["error_code"] == "EVAL_FIXTURE_UNMATCHED"
            field = "user_query" if tool == RESEARCH else "query"
            value = args.get(field)
            keys = sorted(after._keys.get(tool, ()))
            contract = rules[cid]
            if tool in KB | {RESEARCH} and keys:
                if contract["generated"]:
                    key = next((k for k in keys if generated_key(k) == generated_key(value)), None)
                else:
                    key = contract["queries"].get(tool, {}).get(value.strip().casefold()) if isinstance(value, str) else None
            else:
                key = None
            prerequisite = contract["after"].get(key)
            if not keys or after.harness_faults:
                reason = "needs_contract_review"
            elif key is None:
                reason = "query_outside_declared_equivalences"
            elif prerequisite is not None and prerequisite not in consumed:
                reason = "branch_prerequisite_missing"
            elif key in consumed and (contract["generated"] or cid == "dev-s01-012"):
                reason = "one_shot_key_already_consumed"
            else:
                reason = "needs_contract_review"
            rows.append({"case_id": cid, "trace": run["trace"], "invocation": index, "tool": tool,
                         "arguments_summary": args, "allowed_keys": keys,
                         "explicit_query_alternatives": contract["queries"].get(tool, {}),
                         "matched_key": key, "consumed_before": consumed, "prerequisite": prerequisite,
                         "old_refs": old_result.result.get("evidence_refs", []), "reason": reason,
                         "fixture_reason": new_result.result["fixture_mismatch_reason"]})
    assert len(rows) == stats["prior_matches_now_rejected"] == 57
    save(HERE / "protocol-audit.json", {"routes": routes, "replay": stats, "approvals": approvals,
         "review_counts": dict(Counter(r["reason"] for r in rows)), "rejections": rows})
    print("Protocol rejections:", dict(Counter(r["reason"] for r in rows)), flush=True)


def replay_verifier():
    trace = read(prior.PREFLIGHT / "traces/001.json")["trace"]
    variants = []
    for path in sorted((prior.PREFLIGHT / "http").glob("exchange-*.json"))[2:]:
        raw = read(path)
        answer = json.loads(raw["response"]["choices"][0]["message"]["content"])
        text = answer["final_answer"]
        claims = parse_tool_claims(answer["tool_claims"])
        reasons, missing, _ = verify_tool_claims(text, claims, trace["observation_records"])
        detections = [asdict(d) for d in detect_tool_claims(text, (c.tool_name for c in claims))]
        assert not any(d["tool_name"] == "dev" for d in detections)
        variants.append({"exchange": path.name, "sha256": file_hash(path), "reason_codes": reasons,
                         "missing": missing, "detections": detections})
    assert len(variants) == 7
    save(HERE / "verifier-original-replay.json", {"trace_sha256": file_hash(prior.PREFLIGHT / "traces/001.json"),
         "before": read(prior.HERE / "offline/verification.json")["preflight_verifier_reproduction"],
         "after": variants})


if __name__ == "__main__":
    audit()
    replay_verifier()
