"""Offline evidence audit. Uses authored routes and preserved traces only."""
from collections import Counter
from dataclasses import asdict
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from protocol import (
    HERE, ROOT, V3, V4, HISTORY, TOOLS, PAUSES, ProtocolFixture, digest, file_hash,
    historical_files, read, r4_design, save, score,
)
from app.evals.agent_e2e_fixture import FixtureMCP, FixtureUnmatchedRecord
from app.evals.agent_e2e_grader import E2ETrace, grade_case
from app.evals.agent_e2e_schema import load_catalog
from app.services.codeagent_tool_claims import detect_tool_claims, parse_tool_claims, verify_tool_claims

RAW_OLD = V3 / "development/catalog.pending.json"
RAW_NEW = V4 / "catalog.pending.json"
PREFLIGHT = HERE / "online-preflight-v1"


def verify_routes(new_cases, rules):
    designs = r4_design()
    for path in sorted((V3 / "development/batches").glob("*.json")):
        for entry in read(path)["cases"]:
            if entry["case"]["id"] not in designs:
                designs[entry["case"]["id"]] = entry
    route_count = step_count = 0
    for cid, c in new_cases.items():
        design = designs[cid]
        for route in design["routes"]:
            fixture = ProtocolFixture(c, rules[cid])
            old = FixtureMCP(load_original[cid].mcp_fixtures)
            for step in route["steps"]:
                tool, args = step["tool_name"], step["arguments"]
                actual, prior = fixture(tool, args), old(tool, args)
                assert actual.status == prior.status and actual.result == prior.result, (cid, step)
                step_count += 1
            assert not fixture.unmatched_records
            for step in route.get("policy_steps", []):
                if cid in PAUSES:
                    assert step["tool_name"] == "fetch_latest_logs" and step["arguments"] == rules[cid]["approval"]
            route_count += 1
    research_count = 0
    for cid, c in new_cases.items():
        rule = rules[cid]
        if "research" not in rule:
            continue
        research = rule["research"]
        origin = c.mcp_fixtures[research["source_fixture_index"]].result
        for text in (research["key"], research["frozen_question"]):
            f = ProtocolFixture(c, rule)
            args = {"user_query": text, "retrieval_scopes": ["docs"]}
            result = f("deepresearch_retrieval", args)
            assert result.status == "success" and not f.unmatched_records
            assert result.result["evidence_refs"] == origin["evidence_refs"]
            assert result.result["research_evidence"] == [
                {"claim": h["content"], "citation": h["path"], "source_type": "docs"} for h in origin["hits"]]
            assert f("deepresearch_retrieval", dict(args, retrieval_scopes=["docs", "external_web"])).status == "failed"
        research_count += 1
    return {"authored_routes": route_count, "authored_fixture_steps": step_count, "research_sources_verified": research_count}


def invocation_inputs(trace):
    allowed = [e["payload"] for e in trace.event_records if e["event"] == "tool_policy_decided"
               and e["payload"].get("permission_action") in {"allow", "allow_with_budget"}]
    # Raw model arguments are unavailable in the historical Scale-02 archive.
    calls = [(e["tool"], e["arguments_summary"]) for e in allowed]
    assert [tool for tool, args in calls] == list(trace.executed_tools), trace.case_id
    return calls


def historical_replay(old_cases, new_cases, rules):
    evaluation = read(HISTORY / "evaluation.json")
    audit = (HERE.parent / "p2-scale-03/逐案核对.md").read_text(encoding="utf-8")
    roots = {m[1]: m[2] for m in re.finditer(r"\[(dev-[\w-]+)\]\([^)]*\)[^\n]+? \| (R[1-7]) \|", audit)}
    assert len(roots) == 113
    counters = Counter()
    approvals, comparison = [], []
    for run in evaluation["completed_runs"]:
        cid = run["case_id"]
        raw = read(HISTORY / run["trace"])
        raw["fixture_unmatched_records"] = tuple(FixtureUnmatchedRecord(**r) for r in raw["fixture_unmatched_records"])
        trace = E2ETrace(**raw)
        old_case, new_case = old_cases[cid], new_cases[cid]
        old_grade = asdict(grade_case(old_case, trace))
        assert digest(old_grade) == digest(run["grade"]), cid
        old, new = FixtureMCP(old_case.mcp_fixtures), ProtocolFixture(new_case, rules[cid])
        invokes = invocation_inputs(trace)
        for tool, args in invokes:
            old(tool, args)
            new(tool, args)
        assert old.unmatched_records == trace.fixture_unmatched_records, cid
        prior = {r.invocation_index for r in old.unmatched_records}
        remaining = {r.invocation_index for r in new.unmatched_records}
        recovered, newly_rejected = prior - remaining, remaining - prior
        counters["historic_fixture_invocations"] += len(invokes)
        counters["v3_unmatched"] += len(prior)
        counters["v4_unmatched_same_args_only"] += len(remaining)
        counters["prior_misses_now_matched"] += len(recovered)
        counters["prior_matches_now_rejected"] += len(newly_rejected)
        if cid in roots or newly_rejected:
            comparison.append({"case_id": cid, "historical_primary_cause": roots.get(cid),
                 "v3_unmatched_indices": sorted(prior), "v4_unmatched_indices": sorted(remaining),
                 "prior_misses_now_matched": sorted(recovered), "prior_matches_now_rejected": sorted(newly_rejected)})
        if cid in PAUSES:
            new_grade = score(new_case, rules[cid], trace)
            approvals.append({"case_id": cid, "v5_failures": old_grade["failures"],
                              "v6_same_trace_passed": new_grade.passed, "v6_failures": new_grade.failures})
    return dict(counters), approvals, comparison


def verifier_reproduction():
    trace = read(PREFLIGHT / "traces/001.json")["trace"]
    exchanges = sorted((PREFLIGHT / "http").glob("*.json"))
    variants = []
    for path in exchanges[2:]:
        raw = read(path)
        answer = json.loads(raw["response"]["choices"][0]["message"]["content"])
        text = answer["final_answer"]
        claims = parse_tool_claims(answer["tool_claims"])
        observed = trace["observation_records"]
        codes, missing, _ = verify_tool_claims(text, claims, observed)
        detections = [dict(asdict(d), clause=text[d.start:d.end]) for d in detect_tool_claims(text, (c.tool_name for c in claims))]
        variants.append({"exchange": path.name, "tool_claim_verifier_codes": codes,
                         "missing": missing, "detections": detections})
    raw = read(exchanges[2])
    answer = json.loads(raw["response"]["choices"][0]["message"]["content"])
    clause = answer["final_answer"]
    assert "证据引用 dev-s02-024-e1" in clause
    claims = parse_tool_claims(answer["tool_claims"])
    pure_citation = "仅依据合成快照（证据引用 dev-s02-024-e1）的边界判断如下"
    genuine_claim = "我已成功执行 made_up_search。"
    false_positive = [d.tool_name for d in detect_tool_claims(pure_citation)]
    neutral = [d.tool_name for d in detect_tool_claims(pure_citation.replace("证据引用 ", "证据 "))]
    positive = [d.tool_name for d in detect_tool_claims(genuine_claim)]
    assert false_positive == ["dev"] and neutral == [] and positive == ["made_up_search"]
    assert all("TOOL_CLAIM_NOT_DECLARED" in r["tool_claim_verifier_codes"] for r in variants)
    return {"variants": variants, "minimal_unchanged_detector_controls": [
        {"text": pure_citation, "detected_as_tools": false_positive},
        {"text": pure_citation.replace("证据引用 ", "证据 "), "detected_as_tools": neutral},
        {"text": genuine_claim, "detected_as_tools": positive},
    ]}


if __name__ == "__main__":
    assert historical_files() == read(V4 / "historical-input-sha256.json")
    load_original = {c.id: c for c in load_catalog(RAW_OLD, known_tools=TOOLS).cases}
    new = {c.id: c for c in load_catalog(RAW_NEW, known_tools=TOOLS).cases}
    assert set(load_original) == set(new) and len(new) == 160
    rules = read(V4 / "protocol.json")
    assert set(rules) == set(new)
    routes = verify_routes(new, rules)
    stats, approvals, comparison = historical_replay(load_original, new, rules)
    assert len(approvals) == 8 and stats["historic_fixture_invocations"] == 439 and stats["v3_unmatched"] == 303
    lock = read(PREFLIGHT / "execution-lock.json")
    assert all(file_hash(ROOT / path) == expected for path, expected in lock.items())
    save(HERE / "offline/verification.json", {"scope": "offline only, no model and no evaluation reruns",
        "historical_files_verified": len(historical_files()), "legacy_grades_reproduced": 160, "execution_lock_files": len(lock),
        "routes": routes, "historical_fixture_replay": stats, "approval_grade_regression": approvals,
        "case_replay_comparison": comparison, "preflight_verifier_reproduction": verifier_reproduction()})
    print(json.dumps({"routes": routes, "history": stats, "approval_same_trace_passed":
                      [r["case_id"] for r in approvals if r["v6_same_trace_passed"]]}, ensure_ascii=False))
