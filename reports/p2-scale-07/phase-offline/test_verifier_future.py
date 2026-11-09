"""Replay four historical Development rejection events without a model request."""
from collections import Counter
import json
from pathlib import Path

import pytest

from app.services.codeagent_tool_claims import detect_tool_claims, parse_tool_claims, verify_tool_claims

ROOT = Path(__file__).resolve().parents[3]
ARCHIVE = ROOT / "reports/p2-scale-06/dev-run-001-bailian"
REVIEW = ARCHIVE.parent / "online-verifier-review.json"
EVENTS = (
    ("dev-s02-027", 39, 5, 206, ("knowledge_search",)),
    ("dev-s02-029", 41, 5, 215, ("search_knowledge_base",)),
    ("dev-s02-038", 50, 5, 257, ("knowledge_search", "deepresearch_retrieval")),
    ("dev-s02-100", 112, 2, 549, ("fetch_latest_logs",)),
)


def read(path):
    return json.loads(path.read_bytes())


def replay(case_id, ordinal, turn, exchange_id):
    exchange_path = ARCHIVE / f"http/exchange-{exchange_id:05}.json"
    trace_path = ARCHIVE / f"traces/{ordinal:03}.json"
    exchange, trace = read(exchange_path), read(trace_path)["trace"]
    assert exchange["case_id"] == trace["case_id"] == case_id
    archived, = [
        row for row in read(REVIEW)["rows"] if row["case_id"] == case_id and row["turn"] == turn
    ]
    assert archived["exchange"] == exchange_path.relative_to(ROOT).as_posix()
    raw = exchange["response"]["choices"][0]["message"]["content"]
    # Historical Runtime handed truncated structured content through as plain text.
    # Replay the exact Verifier input without depending on today's gateway parser.
    if raw == archived["final_answer"]:
        answer, claims = raw, []
    else:
        structured = json.loads(raw)
        assert structured["action"] == "finish"
        answer, claims = structured["final_answer"], structured["tool_claims"]
    assert answer == archived["final_answer"]
    assert claims == archived["tool_claims"]
    tool_claims = parse_tool_claims(claims)
    observations = []
    for record in trace["event_records"]:
        event, payload = record["event"], record["payload"]
        if event == "tool_call_completed":
            observations.append(payload["observation"])
        if event == "verification_failed" and payload["turn"] == turn:
            before = payload["verification"]
            break
    else:
        raise AssertionError(f"Missing original verifier rejection for {case_id} turn {turn}")

    codes, missing, actions = verify_tool_claims(
        answer, tool_claims, observations,
    )
    names = [item["tool_name"] for item in observations] + [
        claim.tool_name for claim in tool_claims
    ]
    return {
        "case_id": case_id,
        "turn": turn,
        "exchange": exchange_path.relative_to(ROOT).as_posix(),
        "trace": trace_path.relative_to(ROOT).as_posix(),
        "original": before,
        "replay": {
            "reason_codes": codes,
            "missing_evidence": missing,
            "required_next_actions": actions,
            "detections": [
                {"tool": item.tool_name, "kind": item.claim_type,
                 "text": answer[item.start:item.end]}
                for item in detect_tool_claims(answer, names)
            ],
        },
    }


@pytest.mark.parametrize(("case_id", "ordinal", "turn", "exchange_id", "future_tools"), EVENTS)
def test_future_mention_does_not_require_execution_claim(case_id, ordinal, turn, exchange_id, future_tools):
    row = replay(case_id, ordinal, turn, exchange_id)
    before = Counter(
        m for m in row["original"]["missing_evidence"] if m.startswith("declare ")
    )
    after = Counter(
        m for m in row["replay"]["missing_evidence"] if m.startswith("declare ")
    )
    for name in future_tools:
        before[f"declare {name} assertion in tool_claims"] -= 1
    if case_id == "dev-s02-027":
        # The historical deduplicated reason also covered a separate real failed attempt.
        before["declare knowledge_search assertion in tool_claims"] += 1
    assert after == +before


if __name__ == "__main__":
    print(json.dumps([replay(*item[:4]) for item in EVENTS], ensure_ascii=False, indent=2))
