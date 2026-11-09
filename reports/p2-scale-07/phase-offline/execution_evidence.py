"""Recompute Scale-06 interruption and timeout evidence from read-only Development archives."""

import argparse
from datetime import datetime
from hashlib import sha256
import json
from math import ceil
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
ARCHIVE = ROOT / "reports/p2-scale-06"
RUN = ARCHIVE / "dev-run-001-bailian"
TIMEOUT_ORDINALS = (83, 109, 125, 134)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def ref(path):
    return {
        "path": path.relative_to(ROOT).as_posix(),
        "sha256": sha256(path.read_bytes()).hexdigest(),
    }


def exchange(number):
    return RUN / "http" / f"exchange-{number:05}.json"


def summarize_exchange(path):
    row = load(path)
    response = row.get("response")
    choice = (response or {}).get("choices", [{}])[0]
    return {
        "source": ref(path),
        "exchange": row["exchange"],
        "logical_call": row["logical_call"],
        "attempt": row["attempt"],
        "started_at_utc": row["started_at_utc"],
        "finished_at_utc": row["finished_at_utc"],
        "latency_ms": row["latency_ms"],
        "http_status": row.get("status"),
        "transport_failure": row.get("failure"),
        "request_id": row.get("request_id"),
        "complete_json_response": isinstance(response, dict) and bool(choice),
        "finish_reason": choice.get("finish_reason"),
        "response_sha256": row.get("response_sha256"),
        "usage": row.get("usage"),
    }


def timeout_case(ordinal, config):
    score_path = RUN / "scores" / f"{ordinal:03}.json"
    trace_path = RUN / "traces" / f"{ordinal:03}.json"
    score = load(score_path)
    trace = load(trace_path)["trace"]
    case_id = score["case_id"]
    assert trace["case_id"] == case_id and score["outcome"] == "Invalid"
    assert trace["duration_ms"] < 1000 * config["runtime_deadline_seconds"]
    rows = [summarize_exchange(exchange(number)) for number in score["http_exchanges"]]
    assert all(load(exchange(row["exchange"]))["case_id"] == case_id for row in rows)
    assert all(row["attempt"] == 1 for row in rows)
    last = rows[-1]
    last_model_call = trace["model_call_records"][-1]
    terminal = trace["event_records"][-1]
    assert terminal["event"] == "failed"
    assert terminal["payload"]["stop_reason"] == score["invalid_reason"] == trace["stop_reason"]
    if last["transport_failure"] == "TimeoutError":
        assert last["http_status"] is None and not last["complete_json_response"]
        assert last_model_call["error_code"] == "model_transport_error"
        assert not last_model_call["usage_known"]
        classification = "client_socket_timeout"
    else:
        assert last["http_status"] == 200 and last["complete_json_response"]
        assert last["finish_reason"] == "length" and last_model_call["status"] == "succeeded"
        assert trace["stop_reason"] == "model_timeout"
        classification = "request_logical_deadline_exceeded_with_complete_http_response"
    return {
        "case_id": case_id,
        "case_ordinal": ordinal,
        "case_duration_ms": trace["duration_ms"],
        "runtime_model_limit_seconds": config["timeout_seconds_per_logical_call"],
        "runtime_case_limit_seconds": config["runtime_deadline_seconds"],
        "exchanges": rows,
        "runtime_terminal_event_index": len(trace["event_records"]) - 1,
        "runtime_terminal_event": terminal,
        "last_model_call": last_model_call,
        "transport_attempts_observed": len(rows),
        "provider_cancellation_confirmed": None,
        "classification": classification,
        "source": {"trace": ref(trace_path), "score": ref(score_path)},
    }


def interrupted_case():
    case_id = "dev-s02-067"
    paths = [exchange(number) for number in (397, 398, 399)]
    payloads = [load(path) for path in paths]
    rows = [summarize_exchange(path) for path in paths]
    assert all(row["case_id"] == case_id for row in payloads)
    assert all(row["http_status"] == 200 and row["complete_json_response"] for row in rows)
    first_response, index_response, detail_response = [
        row["response"]["choices"][0]["message"] for row in payloads
    ]
    first_tool, = index_response["tool_calls"]
    next_tool, = detail_response["tool_calls"]
    tool_message, = [item for item in payloads[2]["request"]["messages"] if item["role"] == "tool"]
    observation = json.loads(tool_message["content"])
    assert first_tool["id"] == observation["model_tool_call_id"] == tool_message["tool_call_id"]
    assert observation["status"] == "succeeded" and observation["permission_action"] == "allow"
    assert observation["result"]["evidence_refs"] == [f"{case_id}-e1"]
    assert next_tool["id"] != first_tool["id"]
    assert not (RUN / "traces/079.json").exists()
    sentinel_path = RUN / "scores/079.json"
    sentinel = load(sentinel_path)
    assert sentinel["case_id"] == case_id
    assert sentinel["invalid_reason"] == "harness_interrupted" and "grade" not in sentinel
    assert sentinel["duration_ms"] is None and sentinel["terminal_status"] is None
    recovery_path = RUN / "recovery-01.json"
    recovery = load(recovery_path)
    assert recovery["preserved_exchanges"] == 399 and recovery["resume_from_ordinal"] == 80
    assert recovery["interrupted_cases"] == [case_id]
    original_log = ARCHIVE / "online-v1.log"
    resumed_log = ARCHIVE / "online-resume-v1.log"
    original_tail = original_log.read_text(encoding="utf-8").splitlines()[-1]
    resumed_head = resumed_log.read_text(encoding="utf-8").splitlines()[:2]
    assert original_tail.startswith("development 78/160 dev-s02-066 ")
    assert resumed_head[0].startswith("recovery from 80/160")
    assert not (RUN / "runner-error.json").exists()
    return {
        "case_id": case_id,
        "case_ordinal": 79,
        "exchanges": rows,
        "http_observed_span_ms": (
            datetime.fromisoformat(rows[-1]["finished_at_utc"])
            - datetime.fromisoformat(rows[0]["started_at_utc"])
        ).total_seconds() * 1000,
        "first_model_output": first_response["content"],
        "executed_tool_proven_by_next_request": {
            "request": first_tool,
            "observation": observation,
        },
        "second_tool_request": next_tool,
        "second_tool_executed": None,
        "additional_unarchived_model_requests": None,
        "terminal_trace": None,
        "terminal_model_output": None,
        "case_duration_ms": None,
        "contract_grade": None,
        "termination_trigger": None,
        "recovery_invalid_sentinel": sentinel,
        "recovery_record": recovery,
        "original_console_last_line": original_tail,
        "recovered_console_first_lines": resumed_head,
        "source": {
            "original_console": ref(original_log),
            "recovered_console": ref(resumed_log),
            "invalid_sentinel": ref(sentinel_path),
            "recovery": ref(recovery_path),
            "registration": ref(RUN / "registration.json"),
            "resume_start": ref(RUN / "resume-starts/080.json"),
        },
    }


def distribution():
    rows = sorted(load(p)["latency_ms"] for p in (RUN / "http").glob("exchange-*.json"))
    assert len(rows) == 773
    return {
        "population": "all 773 preserved Scale-06 Development HTTP attempts, including interrupted case and timeouts",
        "quantile_method": "nearest rank",
        "count": len(rows),
        "p50_ms": rows[ceil(len(rows) * 0.50) - 1],
        "p95_ms": rows[ceil(len(rows) * 0.95) - 1],
        "p99_ms": rows[ceil(len(rows) * 0.99) - 1],
        "max_ms": rows[-1],
        "at_least_25_s": sum(value >= 25_000 for value in rows),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    config_path = RUN / "model-config.json"
    config = load(config_path)
    results = {
        "interruption-evidence.json": interrupted_case(),
        "timeout-evidence.json": {
            "source_model_config": ref(config_path),
            "cases": [timeout_case(index, config) for index in TIMEOUT_ORDINALS],
            "http_latency": distribution(),
        },
    }
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, result in results.items():
        with (args.output_dir / name).open("x", encoding="utf-8", newline="\n") as output:
            json.dump(result, output, ensure_ascii=False, indent=2)
            output.write("\n")


if __name__ == "__main__":
    main()
