"""Reproduce a separate detector limitation from a preserved Development response."""
from dataclasses import asdict
from pathlib import Path
import json
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from app.services.codeagent_tool_claims import detect_tool_claims, parse_tool_claims, verify_tool_claims


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


directory = HERE / "dev-run-001-bailian"
score = read(directory / "scores/046.json")
trace = read(directory / "traces/046.json")["trace"]
exchange = score["http_exchanges"][-1]
response = read(directory / f"http/exchange-{exchange:05}.json")
assert response["case_id"] == score["case_id"] == "dev-s02-034"
decision = json.loads(response["response"]["choices"][0]["message"]["content"])
text = decision["final_answer"]
claims = parse_tool_claims(decision["tool_claims"])
observed = trace["observation_records"]
before, missing, _ = verify_tool_claims(text, claims, observed)
main, separator, recommended = text.partition("建议的下一步：")
assert separator and recommended
without_recommendations, _, _ = verify_tool_claims(main, claims, observed)
assert "TOOL_CLAIM_NOT_DECLARED" in before and "TOOL_CLAIM_NOT_DECLARED" not in without_recommendations
assert trace["evidence_refs"] == ["dev-s02-034-e1"] and score["matched"] == 1
assert "未返回证据" in main and "D-rev-36" not in main and "275" not in main
data = {
    "case_id": score["case_id"], "exchange": f"http/exchange-{exchange:05}.json",
    "trace": "traces/046.json", "score": "scores/046.json", "request_id": response["request_id"],
    "raw_reason_codes": before, "raw_missing": missing,
    "matches": [asdict(item) | {"text": text[item.start:item.end]}
                for item in detect_tool_claims(text, [o["tool_name"] for o in observed])],
    "after_removing_future_recommendations_offline_only": without_recommendations,
    "observed_refs": trace["evidence_refs"], "matched_fixtures": score["matched"],
    "independent_failure": "The response denied that any evidence was returned and omitted the observed version and limit.",
    "raw_outcome": score["outcome"],
    "scope": "one confirmed separate false rejection during frozen Development; no live re-run or score change",
}
(HERE / "verifier-additional-finding.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                                                     encoding="utf-8")
