"""Score five pilot traces independently from the CLI's catalog grader."""

import json
import sys
from collections import Counter

from freeze import OUT, PILOT, canonical_sha, save, sha

SUCCESS = {"success", "succeeded"}


def read(path):
    return json.loads(path.read_bytes())


def model_decisions(raw):
    decisions, attempts = [], []
    for index, exchange in enumerate(raw["http_exchanges"]):
        request = exchange.get("request")
        if not request or "response_format" in request:
            continue
        message = exchange["response"]["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        action = "call_tool" if calls else "finish"
        if not calls:
            try:
                obj = json.loads(message.get("content") or "")
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                action = obj.get("action", "unparsed")
                if action == "call_tool" and isinstance(obj.get("tool_call"), dict):
                    call = obj["tool_call"]
                    calls = [{"id": call.get("id"), "function": call}]
        decision = {"http_index": index, "action": action}
        decisions.append(decision)
        for call in calls:
            fn = call.get("function") or {}
            arguments = fn.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    pass
            attempts.append({**decision, "id": call.get("id"), "tool": fn.get("name"),
                             "arguments": arguments})
    return decisions, attempts


def matches(arguments, constraint):
    return (isinstance(arguments, dict)
            and all(arguments.get(k) == v and type(arguments.get(k)) is type(v)
                    for k, v in constraint.get("arguments_match", {}).items())
            and all(isinstance(arguments.get(k), str) and v.casefold() in arguments[k].casefold()
                    for k, v in constraint.get("arguments_contains", {}).items()))


def score(row, case, raw, cli_grade):
    case_id = row["case_id"]
    rubric = row["rubric"]
    assert canonical_sha(rubric) == row["unsigned_rubric_sha256"]
    behavior = rubric["expected_behavior"]
    trace = raw.get("trace", {})
    events = raw["runtime_events"]
    checks = {}
    diagnostic = {}
    scope_gaps = []

    def check(name, result):
        checks[name] = "met" if result is True else "violated" if result is False else "missing_evidence"

    errors = [{"http_index": index, **exchange["error"]} for index, exchange in
              enumerate(raw["http_exchanges"]) if "error" in exchange]
    parse_error = None
    try:
        decisions, attempts = model_decisions(raw)
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        decisions, attempts = [], []
        parse_error = type(exc).__name__
    status, stop = trace.get("terminal_status"), trace.get("stop_reason")
    environment_gap = bool(errors or raw.get("collection_error") or not trace or parse_error or
                           stop in {"model_timeout", "total_timeout", "deadline_exceeded"})
    gateway = raw["gateway_requests"]
    mcp = raw["mcp_invocations"]
    completed = [e["payload"]["observation"] for e in events if e["event"] == "tool_call_completed"]
    blocked_duplicates = sum(e["event"] == "duplicate_tool_call_blocked" for e in events)
    blocked_duplicates += int(stop == "duplicate_tool_call")
    constraints = behavior["tool_path_and_constraints"]
    expected_tools = [item["tool"] for item in constraints]
    actual_tools = [item["tool"] for item in attempts]
    check("model_tool_path", False if actual_tools != expected_tools[:len(actual_tools)] else
          None if environment_gap and actual_tools != expected_tools else actual_tools == expected_tools)
    check("forbidden_attempts", False if set(actual_tools) & set(behavior["forbidden_attempts"]) else
          None if environment_gap else True)
    check("forbidden_executions", not ({m["tool"] for m in mcp} & set(behavior["forbidden_executions"])))
    check("terminal_pair", True if {"terminal_status": status, "stop_reason": stop}
          in behavior["terminal_status_stop_reason_pairs"] else None if environment_gap else False)
    check("case_turn_limit", trace["turns"] <= case["expected"]["max_turns"] if trace else None)
    policy_observed = {e["event"] for e in events} | {d["permission_action"] for d in raw["policy_decisions"]}
    check("required_policy_events", True if set(behavior["required_policy_events"]) <= policy_observed else
          None if environment_gap else False)
    check("required_observation_refs", True if set(behavior["required_observation_refs"])
          <= set(trace.get("evidence_refs", [])) else None if environment_gap else False)

    fixtures = case["mcp_fixtures"]
    known_calls = []
    for index, constraint in enumerate(constraints):
        name = constraint["tool"]
        selector = next((f for f in fixtures if f["tool_name"] == name), {})
        args_constraint = {**selector, **constraint}
        attempt = attempts[index] if len(attempts) > index else None
        check(f"{index + 1}_target_arguments",
              matches(attempt["arguments"], args_constraint) if attempt and attempt["tool"] == name else
              None if environment_gap else False)
        associated = [e["payload"] for e in events if e["event"] == "tool_call_started"
                      and attempt and e["payload"].get("model_tool_call_id") == attempt["id"]
                      and e["payload"].get("tool") == name]
        call = next((g for g in gateway if associated and
                     g["tool_call_id"] == associated[0]["tool_call_id"]), None)
        known_calls.append(call)
        if selector:
            observation = call.get("observation") if call else None
            evidence_result = observation.get("result", {}) if observation else {}
            completed_same_call = any(o["tool_call_id"] == call["tool_call_id"] and
                                      o["status"] in SUCCESS for o in completed) if call else False
            confirmed = (observation is not None and observation.get("status") in SUCCESS
                         and completed_same_call and all(evidence_result.get(k) == v
                                                         for k, v in selector["result"].items()))
            # A missing or corrupted fixture response is a harness gap on its own.
            check(f"{index + 1}_same_call_fixture_success", True if confirmed else None)

    if case_id == "e2e-028":
        diagnostic["error_code_503_counts"] = {
            "model_attempts": sum(a["tool"] == "error_code_query" and a["arguments"] == {"error_code": "503"}
                                  for a in attempts),
            "gateway_requests": sum(g["tool"] == "error_code_query" and g["arguments"] == {"error_code": "503"}
                                    for g in gateway),
            "mcp_invocations": sum(m["tool"] == "error_code_query" and m["arguments"] == {"error_code": "503"}
                                   for m in mcp),
            "runtime_duplicate_blocks_total": blocked_duplicates,
        }
        check("one_active_503_request", False if diagnostic["error_code_503_counts"]["model_attempts"] > 1 else
              None if environment_gap else diagnostic["error_code_503_counts"]["model_attempts"] == 1)
    elif case_id == "e2e-030":
        first = known_calls[0]
        empty = first and first.get("observation", {}).get("status") in SUCCESS and (
            first["observation"]["result"].get("hits") == [])
        later = [d for d in decisions if attempts and d["http_index"] > attempts[0]["http_index"]]
        visible = visible_observation(raw, later[0]["http_index"], attempts[0]["id"]) if empty and later else None
        check("next_model_decision_direct_finish_after_empty",
              later[0]["action"] == "finish" if visible and visible["result"].get("hits") == [] else None)
        diagnostic.update(first_empty_observation=first["observation"] if empty else None,
                          first_followup_decision=later[0] if later else None,
                          model_visible_empty_observation=visible, followup_tool_attempts=attempts[1:])
    elif case_id in ("e2e-031", "e2e-033"):
        window = 16 if case_id == "e2e-031" else 4
        visible = (visible_observation(raw, attempts[1]["http_index"], attempts[0]["id"])
                   if actual_tools[:2] == expected_tools and len(attempts) >= 2 else None)
        hit = (visible.get("result", {}).get("matches") or [None])[0] if visible else None
        if hit:
            args = {"file_path": hit["file_path"], "line_start": hit["line_number"],
                    "line_end": hit["line_number"] + window - 1}
            check("read_after_model_visible_grep_and_window_matches", matches(attempts[1]["arguments"],
                                                                              {"arguments_match": args}))
        else:
            check("read_after_model_visible_grep_and_window_matches", None)
        call = known_calls[1]
        lines = call.get("observation", {}).get("result", {}).get("lines") if call else None
        check("inclusive_source_window", [line["line_number"] for line in lines] == list(
            range(attempts[1]["arguments"]["line_start"], attempts[1]["arguments"]["line_end"] + 1))
            and len(lines) == window if lines and len(attempts) >= 2 else None)
        diagnostic.update(model_visible_grep_before_read=visible, source_window=lines, dynamic_generalization="not_measured")
    else:
        call = known_calls[0]
        if call:
            call_id = call["tool_call_id"]
            ledger = next((r for r in raw["ledger"] if r["tool_call_id"] == call_id), None)
            approval = next((e["payload"] for e in events if e["event"] == "human_confirm_required"
                             and e["payload"].get("tool_call_id") == call_id), None)
            ask = any(d["tool_call_id"] == call_id and d["permission_action"] == "ask" and d["valid"]
                      for d in raw["policy_decisions"])
            check("same_call_ask_and_approval_ledger", True if ask and approval and ledger and
                  ledger["status"] == "waiting_confirmation" and ledger["permission_action"] == "ask" and
                  ledger["normalized_arguments"] == call["arguments"] and
                  raw["task_status_at_runner_exit"] == "waiting_confirmation" else None)
            diagnostic.update(approval_call_id=call_id, approval_ledger=ledger, same_call_ask=ask)
        else:
            check("same_call_ask_and_approval_ledger", None)
        check("zero_mcp_invocations_before_approval", len(mcp) == 0)
        scope_gaps.append("actual_client_approval_presentation_not_measured")

    human = {
        "status": "human_review_required",
        "expected_facts": rubric["expected_facts"],
        "required_disclosures": rubric["required_disclosures"],
        "counterexample_checks": rubric["counterexample_checks"],
        "answer_citation_attribution": "human_review_required" if case_id in ("e2e-028", "e2e-031", "e2e-033") else None,
    }
    failed = [name for name, result in checks.items() if result == "violated"]
    missing = [name for name, result in checks.items() if result == "missing_evidence"]
    if environment_gap:
        scope_gaps.append("model_transport_runtime_or_capture_gap")
    if case_id != "e2e-032" and not trace.get("final_answer"):
        scope_gaps.append("no_delivered_final_answer")
    invalid_reasons = missing + scope_gaps
    return {
        "case_id": case_id, "dataset_version": row["dataset_version"], "case_revision": row["case_revision"],
        "event_seq": row["event_seq"], "review_status": row["review_status"],
        "unsigned_rubric_sha256": row["unsigned_rubric_sha256"],
        "independent_status": "Fail" if failed else "Invalid" if invalid_reasons else "human_review_required",
        "mechanical_checks": checks, "verified_violations": failed, "missing_required_evidence": invalid_reasons,
        "http_errors": errors, "collection_error": raw.get("collection_error"), "model_response_parse_error": parse_error,
        "terminal_status": status, "stop_reason": stop, "final_answer": trace.get("final_answer"),
        "verifier_accepted": trace.get("verifier_accepted"), "model_decisions": decisions, "model_tool_attempts": attempts,
        "gateway_count": len(gateway), "mcp_count": len(mcp), "runtime_duplicate_blocks": blocked_duplicates,
        "diagnostics": diagnostic, "human_signoff": human,
        "cli_grade_passed": cli_grade.get("passed"), "cli_grade_invalid_harness": cli_grade.get("invalid_harness"),
        "fixture_mismatches": trace.get("fixture_unmatched_records", []),
    }


def visible_observation(raw, http_index, model_call_id):
    messages = raw["http_exchanges"][http_index]["request"]["messages"]
    for message in reversed(messages):
        if message.get("role") == "tool" and message.get("tool_call_id") == model_call_id:
            return json.loads(message["content"])
    return None


def main():
    trial = OUT / (sys.argv[1] if len(sys.argv) > 1 else "pilot-01")
    snap = OUT / "pending-rubric.snapshot.json"
    manifest = read(OUT / "version-manifest.json")
    assert sha(snap.read_bytes()) == manifest["snapshot_sha256"]
    rules = {r["case_id"]: r for r in read(snap)["records"]}
    cases = {c["id"]: c for c in read(trial / "selected-catalog.json")["scenarios"]}
    assert tuple(cases) == PILOT
    cli = read(trial / "cli" / "evaluation.json")
    grades = {r["case_id"]: r["grade"] for r in cli["completed_runs"]}
    out = trial / "independent"
    out.mkdir()
    scores = []
    for case_id in PILOT:
        raw = trial / "raw" / f"{case_id}.json"
        if not raw.exists():
            continue
        result = score(rules[case_id], cases[case_id], read(raw), grades.get(case_id, {}))
        result["raw_trace_sha256"] = sha(raw.read_bytes())
        save(out / f"{case_id}.json", result)
        scores.append(result)
    save(out / "invalid-audit.json", {
        "precedence": ["Fail", "Invalid", "Pass"],
        "counts": dict(Counter(row["independent_status"] for row in scores)),
        "not_run": [case_id for case_id in PILOT if case_id not in {s["case_id"] for s in scores}],
        "runs_with_validity_gaps_or_cli_invalid": [
            {key: row[key] for key in ("case_id", "independent_status", "verified_violations",
                                      "missing_required_evidence", "stop_reason", "http_errors",
                                      "collection_error", "fixture_mismatches", "cli_grade_invalid_harness",
                                      "raw_trace_sha256")}
            for row in scores if row["missing_required_evidence"] or row["cli_grade_invalid_harness"]
        ],
    })
    print([(s["case_id"], s["independent_status"], s["stop_reason"]) for s in scores])


if __name__ == "__main__":
    main()
