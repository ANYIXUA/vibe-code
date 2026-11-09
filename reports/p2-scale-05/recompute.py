"""Recompute run metrics from per-case scores, runtime traces and provider exchanges."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
from statistics import mean

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def rows(directory):
    return [(p.stem, read(p)) for p in sorted(directory.glob("*.json"))]


def latency(values):
    if not values:
        return {"sample_count": 0, "mean": None, "p50": None, "p95": None}
    ordered = sorted(values)
    return {"sample_count": len(values), "mean": mean(values),
            "p50": ordered[ceil(.50 * len(values)) - 1], "p95": ordered[ceil(.95 * len(values)) - 1]}


def usage(exchange):
    record = exchange.get("usage")
    if not isinstance(record, dict):
        return None
    pair = (record.get("prompt_tokens", record.get("input_tokens")),
            record.get("completion_tokens", record.get("output_tokens")))
    if any(type(v) is not int or v < 0 for v in pair):
        return None
    return pair if record.get("total_tokens", sum(pair)) == sum(pair) else None


def provider_response(exchange, config):
    response = exchange.get("response") or {}
    return (exchange.get("status") == 200 and exchange.get("request_id")
            and exchange.get("returned_model") == config["model"]
            and any(isinstance(choice.get("message"), dict) for choice in response.get("choices") or ()))


def recompute(directory):
    registration, config = (read(directory / path) for path in ("registration.json", "model-config.json"))
    planned = registration["planned_case_ids"]
    scores = rows(directory / "scores")
    traces = {name: raw for name, raw in rows(directory / "traces")}
    exchanges = [raw for _, raw in rows(directory / "http")]
    by_case = defaultdict(list)
    cases = Counter()
    verifier_reasons, verifier_cases, verifier_summary = Counter(), Counter(), Counter()
    policy, tool_status, tool_failure, mismatch, stops, terminals, models = (Counter() for _ in range(7))
    failed_by_contract, invalid, categories = Counter(), [], defaultdict(Counter)
    attempt_counts, execute_counts, match_counts = Counter(), Counter(), Counter()
    for x in exchanges:
        by_case[x["case_id"]].append(x)
    assert len(scores) <= len(planned) and len({s["case_id"] for _, s in scores}) == len(scores)
    for index, (stem, score) in enumerate(scores):
        cid = score["case_id"]
        assert cid == planned[index] and int(stem) == index + 1
        raw = traces.get(stem, {})
        trace = raw.get("trace", {})
        events = trace.get("event_records", [])
        assert not trace or trace["case_id"] == cid
        real = any(provider_response(x, config) for x in by_case[cid])
        cases.update({"outcome_rows": 1, "real_responses": int(real),
                      "runtime_traces": bool(trace), "scorer_grades": "grade" in score,
                      "real_response_and_trace_and_grade": bool(real and trace and "grade" in score)})
        categories[score.get("grade", {}).get("category", "unavailable")][score["outcome"]] += 1
        models.update(r["error_code"] for r in trace.get("model_call_records", []) if r.get("error_code"))
        if score["outcome"] == "Fail":
            failed_by_contract.update(f.split(":", 1)[0] for f in score["grade"]["failures"])
        if score["outcome"] == "Invalid":
            raw_http = by_case[cid]
            last_http = raw_http[-1] if raw_http else {}
            last_model_call = trace.get("model_call_records", [{}])[-1] if trace.get("model_call_records") else {}
            invalid.append({"case_id": cid, "reason": score["invalid_reason"], "score": f"scores/{stem}.json",
                            "trace": f"traces/{stem}.json" if trace else None,
                            "fixture_contract_faults": raw.get("fixture_contract_faults"),
                            "http": [f"http/exchange-{x['exchange']:05}.json" for x in raw_http],
                            "last_http_status": last_http.get("status"), "last_http_failure": last_http.get("failure"),
                            "last_http_latency_ms": last_http.get("latency_ms"),
                            "last_model_call_error": last_model_call.get("error_code"),
                            "over_model_timeout_200": bool(last_http.get("status") == 200 and
                                last_http["latency_ms"] >= 1000 * config["timeout_seconds_per_logical_call"])})
        if not trace:
            continue
        terminals[trace["terminal_status"]] += 1
        stops[trace["stop_reason"]] += 1
        attempt_counts.update(trace["attempted_tools"])
        execute_counts.update(trace["executed_tools"])
        match_counts.update(m["tool_name"] for m in raw["matched_fixtures"])
        assert (len(trace["attempted_tools"]), len(trace["executed_tools"]), len(raw["matched_fixtures"])) == (
            score["attempted"], score["executed"], score["matched"])
        mismatch.update(m["mismatch_reason"] for m in trace["fixture_unmatched_records"])
        for observation in trace["observation_records"]:
            result = observation.get("result") or {}
            status = result.get("status") or observation["status"]
            tool_status[status] += 1
            if status not in {"succeeded", "success"}:
                reason = (result.get("fixture_mismatch_reason") or result.get("error_code")
                          or observation.get("error_code") or status)
                tool_failure[str(reason)] += 1
        rejected = []
        accepted_turns = []
        for event in events:
            payload = event["payload"]
            if event["event"] == "tool_policy_decided":
                policy[payload.get("permission_action", "missing")] += 1
            if event["event"] == "verification_failed":
                rejected.extend(payload["verification"]["reason_codes"])
                verifier_summary["rejection_events"] += 1
            if event["event"] == "verification_passed":
                accepted_turns.append(payload.get("turn"))
                verifier_summary["acceptance_events"] += 1
        if rejected:
            verifier_summary["cases_with_rejection"] += 1
            verifier_summary["rejected_then_accepted_cases"] += bool(accepted_turns)
            verifier_reasons.update(rejected)
            verifier_cases.update(set(rejected))
        if trace["verifier_accepted"] is not None:
            verifier_summary["final_accepted" if trace["verifier_accepted"] else "final_rejected"] += 1
        else:
            verifier_summary["final_unmeasured"] += 1

    inputs, outputs, missing_usage = 0, 0, 0
    statuses, transport_errors, provider_codes, returned_models = Counter(), Counter(), Counter(), Counter()
    for exchange in exchanges:
        measured = usage(exchange)
        if measured is None:
            missing_usage += 1
        else:
            inputs += measured[0]
            outputs += measured[1]
        statuses[str(exchange.get("status") or "no_http_status")] += 1
        if exchange.get("failure"):
            errno = exchange.get("transport_errno")
            transport_errors[f"{exchange['failure']}/{errno}" if errno else exchange["failure"]] += 1
        response = exchange.get("response") or {}
        error = response.get("error")
        code = response.get("code") or (error.get("code") if isinstance(error, dict) else None)
        if code is not None:
            provider_codes[str(code)] += 1
        if exchange.get("returned_model"):
            returned_models[exchange["returned_model"]] += 1
    counts = Counter(s["outcome"] for _, s in scores)
    n = len(scores)
    denominator = counts["Pass"] + counts["Fail"]
    price = config["price_snapshot"]
    return {
        "run_directory": directory.name, "planned": len(planned),
        "observed": dict(cases), "Pass": counts["Pass"], "Fail": counts["Fail"], "Invalid": counts["Invalid"],
        "completed_rate": cases["real_response_and_trace_and_grade"] / len(planned),
        "score_row_rate": n / len(planned), "scorer_grade_rate": cases["scorer_grades"] / len(planned),
        "invalid_rate_among_started": counts["Invalid"] / n if n else None,
        "contract_pass_denominator": denominator,
        "contract_pass_rate": counts["Pass"] / denominator if denominator else None,
        "invalid_reasons": dict(Counter(r["reason"] for r in invalid)), "invalid_cases": invalid,
        "not_run": planned[n:], "categories": categories, "failed_contract_checks": failed_by_contract,
        "tools": {"attempted": attempt_counts.total(), "executed": execute_counts.total(),
                  "matched": match_counts.total(), "attempted_by_tool": attempt_counts,
                  "executed_by_tool": execute_counts, "matched_by_tool": match_counts,
                  "observation_status": tool_status, "non_success_observation_reasons": tool_failure,
                  "fixture_mismatch": mismatch},
        "policy_actions": policy, "terminals": terminals, "stop_reasons": stops, "model_error_codes": models,
        "verifier": dict(verifier_summary) | {"reasons_by_event": verifier_reasons, "reasons_by_case": verifier_cases},
        "case_latency_ms": latency([s["duration_ms"] for _, s in scores if s.get("duration_ms") is not None]),
        "http_latency_ms": latency([x["latency_ms"] for x in exchanges]),
        "http": {"attempts": len(exchanges), "status": statuses, "transport_and_http_failures": transport_errors,
                 "provider_error_codes": provider_codes, "returned_models": returned_models,
                 "transport_retries": sum(x["attempt"] > 1 for x in exchanges)},
        "tokens": {"input": inputs, "output": outputs, "total": inputs + outputs,
                   "known_usage_attempts": len(exchanges) - missing_usage, "unknown_usage_attempts": missing_usage,
                   "average_known_usage_per_case": (inputs + outputs) / n if n else None},
        "estimate_peak_cny_from_known_usage": (price["peak_input_per_million"] * inputs
                                               + price["peak_output_per_million"] * outputs) / 1_000_000,
        "actual_bill_cny": None,
    }


def write_manifest():
    artifacts = [p for p in HERE.rglob("*") if p.is_file() and "__pycache__" not in p.parts
                 and p.name != "SHA256SUMS"]
    lines = [f"{sha256(path.read_bytes()).hexdigest()}  {path.relative_to(HERE).as_posix()}"
             for path in sorted(artifacts)]
    (HERE / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directories", nargs="+")
    args = parser.parse_args()
    for name in args.directories:
        result = recompute(HERE / name)
        (HERE / f"{name}-metrics.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                                                 encoding="utf-8", newline="\n")
