"""Extract source-linked review inputs without mutating historical artifacts."""
from collections import Counter
from pathlib import Path
import json
import re
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PREVIOUS = HERE.parent / "p2-scale-05"
BASELINE = PREVIOUS / "dev-run-001-bailian"
sys.path[:0] = [str(PREVIOUS), str(HERE.parent / "p2-scale-04"), str(ROOT)]
from recompute import read, rows
from protocol import TOOLS, V4, file_hash, load_catalog, save
from run_online import development_rules
from offline.verify import invocation_inputs
from app.evals.agent_e2e_grader import E2ETrace
from app.services.codeagent_tool_claims import detect_tool_claims, parse_tool_claims, verify_tool_claims
from app.services.model_errors import ModelGatewayError
from app.services.model_gateway import ModelGateway


def evidence(directory):
    cases = {c.id: c for c in load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases}
    http = {x["exchange"]: x for _, x in rows(directory / "http")}
    for stem, score in rows(directory / "scores"):
        trace_path = directory / "traces" / f"{stem}.json"
        if not trace_path.exists():
            continue
        raw = read(trace_path)
        trace = raw["trace"]
        exchanges = [http[index] for index in score["http_exchanges"]]
        paths = {"trace": trace_path.relative_to(ROOT).as_posix(),
                 "score": (directory / "scores" / f"{stem}.json").relative_to(ROOT).as_posix()}
        yield cases[score["case_id"]], score, trace, raw, exchanges, paths


def response_path(directory, exchange):
    return (directory / "http" / f"exchange-{exchange['exchange']:05}.json").relative_to(ROOT).as_posix()


def rejected_answers(directory, trace, exchanges):
    # Runtime verifies exactly the last finalize decision before requesting another model turn.
    decisions = {}
    for exchange in exchanges:
        try:
            message = exchange["response"]["choices"][0]["message"]
            turn, = [int(m[1]) for item in exchange["request"]["messages"]
                     if item["role"] == "system" and isinstance(item["content"], str)
                     and (m := re.match(r"Execution budget: turn (\d+) of ", item["content"]))]
            decision = ModelGateway._parse_agent_decision(message)
        except (KeyError, IndexError, ValueError, TypeError, ModelGatewayError):
            continue
        if decision.action == "finish":
            decisions[turn] = (exchange, decision)
    observed = []
    for event in trace["event_records"]:
        payload = event["payload"]
        if event["event"] == "tool_call_completed":
            observed.append(payload["observation"])
        if event["event"] not in {"verification_failed", "verification_passed"}:
            continue
        if event["event"] == "verification_passed":
            continue
        verification = payload["verification"]
        codes = [code for code in verification["reason_codes"] if code.startswith("TOOL_CLAIM_")]
        match = decisions.get(payload.get("turn"))
        row = {"turn": payload.get("turn"), "codes": codes, "all_codes": verification["reason_codes"],
               "missing": verification["missing_evidence"],
               "tool_events": [{"tool": o["tool_name"], "status": o["status"],
                                "call_id": o.get("model_tool_call_id"), "policy": o.get("permission_action")}
                               for o in observed]}
        if match is not None:
            exchange, decision = match
            from dataclasses import asdict
            answer = decision.final_answer
            claims = decision.tool_claims
            names = [o["tool_name"] for o in observed] + [c.tool_name for c in claims]
            replay_codes, _, _ = verify_tool_claims(answer, claims, observed)
            row.update(exchange=response_path(directory, exchange), final_answer=answer,
                       tool_claims=[asdict(c) for c in claims],
                       replay_codes=replay_codes,
                       detections=[{"tool": d.tool_name, "type": d.claim_type, "span": answer[d.start:d.end]}
                                   for d in detect_tool_claims(answer, names)])
        yield row


def main():
    import argparse
    cli = argparse.ArgumentParser()
    cli.add_argument("mode", choices=("fixture", "fail", "verifier"))
    mode = cli.parse_args().mode
    rules = development_rules()
    for case, score, trace, raw, exchanges, paths in evidence(BASELINE):
        if mode == "fixture" and trace["fixture_unmatched_records"]:
            invocations = invocation_inputs(E2ETrace(**trace))
            seen = {m["invocation_index"]: m["fixture_key"] for m in raw["matched_fixtures"]}
            print(case.id, case.query)
            for m in trace["fixture_unmatched_records"]:
                index = m["invocation_index"]
                print(index, m["mismatch_reason"], invocations[index - 1], "prior", {i:k for i,k in seen.items() if i<index})
            for f in case.mcp_fixtures:
                print("expected", f.tool_name, f.arguments_match, f.arguments_contains, f.status)
        if mode == "fail" and score["outcome"] == "Fail":
            print(case.id, score["stop_reason"], score["grade"]["failures"], "tools", trace["executed_tools"],
                  "obs", [o["status"] for o in trace["observation_records"]])
        if mode == "verifier":
            for row in rejected_answers(BASELINE, trace, exchanges):
                print(case.id, json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()

