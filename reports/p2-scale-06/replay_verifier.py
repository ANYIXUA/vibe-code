"""Compare the same archived answer spans with the corrected claim detector."""
from collections import Counter

from inspect_history import HERE, read, save
from app.services.codeagent_tool_claims import detect_tool_claims


def replay():
    result = []
    for row in read(HERE / "phase-a/verifier-events.json"):
        if not row["false_tools"]:
            continue
        answer = row["final_answer"]
        names = {o["tool"] for o in row["tool_events"]} | {c["tool_name"] for c in row["tool_claims"]}
        after = {claim.tool_name for claim in detect_tool_claims(answer, names)}
        removed = sorted(set(row["false_tools"]) - after)
        residual = sorted(set(row["false_tools"]) & after)
        result.append({
            "case_id": row["case_id"], "turn": row["turn"], "exchange": row["exchange"],
            "false_tools_before": row["false_tools"], "removed": removed, "residual": residual,
            "future_residual": sorted(set(row["future_false_tools"]) & after),
            "other_rejection_codes": row["independent_rejection_codes"],
        })
    return {
        "total_reviewed": len(result), "all_false_tools_removed": sum(not r["residual"] for r in result),
        "residual_events": sum(bool(r["residual"]) for r in result),
        "future_residual_events": sum(bool(r["future_residual"]) for r in result),
        "remaining_false_tools": dict(Counter(t for r in result for t in r["residual"])),
        "rows": result,
    }


if __name__ == "__main__":
    result = replay()
    print({k: v for k, v in result.items() if k != "rows"})
    for r in result["rows"]:
        if r["residual"]:
            print(r)

