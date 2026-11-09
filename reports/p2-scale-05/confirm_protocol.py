"""Verify that the protocol overlay recovers only the two confirmed wrong rejections."""
from audit import HERE, prior
from protocol import V4, TOOLS, read, save, file_hash
from run_online import development_rules, OVERLAY
from app.evals.agent_e2e_schema import load_catalog


def main():
    baseline = read(HERE / "protocol-audit.json")
    old = {c.id: c for c in load_catalog(prior.RAW_OLD, known_tools=TOOLS).cases}
    new = {c.id: c for c in load_catalog(prior.RAW_NEW, known_tools=TOOLS).cases}
    rules = development_rules()
    prior.load_original = old
    authored = prior.verify_routes(new, rules)
    stats, approvals, comparisons = prior.historical_replay(old, new, rules)
    still_rejected = {(row["case_id"], i) for row in comparisons for i in row["prior_matches_now_rejected"]}
    restored = [row for row in baseline["rejections"] if (row["case_id"], row["invocation"]) not in still_rejected]
    assert authored == baseline["routes"]
    assert len(restored) == 2 and all(r["case_id"] == "dev-s01-010" for r in restored)
    assert {r["arguments_summary"]["query"].casefold() for r in restored} == set(read(OVERLAY)["dev-s01-010"])
    assert len(still_rejected) == stats["prior_matches_now_rejected"] == 55
    assert stats["prior_misses_now_matched"] == 0
    kept = [r | {"decision": "retained"} for r in baseline["rejections"]
            if (r["case_id"], r["invocation"]) in still_rejected]
    save(HERE / "protocol-acceptance.json", {
        "overlay_sha256": file_hash(OVERLAY), "base_protocol_sha256": file_hash(V4 / "protocol.json"),
        "restored": [r | {"decision": "false_rejection_restored",
                          "basis": "case explicitly permits descriptive text outside the exact partition key"}
                     for r in restored],
        "retained": kept, "after_replay": stats, "unchanged_authored_routes": authored,
        "approval_replay": approvals,
        "scope": "historical redacted parameters only; no model executed and no original artifacts modified",
    })


if __name__ == "__main__":
    main()
