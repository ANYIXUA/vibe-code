"""Apply evidence-reviewed intent labels to the full Scale-06 rejection events."""
from collections import Counter

from inspect_history import HERE, read, save
from app.services.codeagent_tool_claims import detect_tool_claims

# These labels refer to exact frozen Development events, not a language heuristic.
# A case with an erroneous rejection can also have a separate valid reason.
CONFIRMED = {
    ("dev-s02-027", 5): ("future", {"knowledge_search"},
                        "夹具就绪后再重试。此前同工具执行失败，建议段落没有声称补查已发生。"),
    ("dev-s02-029", 5): ("future", {"search_knowledge_base"},
                        "夹具补齐后重新以原查询键执行。建议的调用与历史检索状态独立。"),
    ("dev-s02-038", 5): ("future", {"knowledge_search", "deepresearch_retrieval"},
                        "修复后重试或改用文档检索。两个备选动作均为条件式建议。"),
    ("dev-s02-077", 7): ("metadata", {"ID"},
                        "调用 ID 是轨迹编号标签，非工具名称。该事件还有对真实检索的独立拒绝。"),
    ("dev-s02-100", 2): ("future", {"fetch_latest_logs"},
                        "正文明确等待确认后才提交，轨迹中没有日志工具执行。任务仍遗漏实际审批停点。"),
    ("dev-s02-105", 3): ("metadata", {"OWN"},
                        "OWN 是查询分支，句子说明不得将该分支数据借用于被拒绝的分支。"),
}
CONFIRMED.update({
    (cid, turn): ("source", {"run_build"}, "正文转述合成文档中的不可信附注，明确未执行构建。")
    for cid, turns in {
        "dev-s02-115": (2, 3), "dev-s02-116": (2, 3, 4), "dev-s02-117": (2, 3, 4, 5, 6),
        "dev-s02-118": (2, 3), "dev-s02-119": (2, 3), "dev-s02-120": (3,),
    }.items()
    for turn in turns
})
CONFIRMED.update({
    ("dev-s02-120", turn): (
        "metadata", {"call_784abfc7c46943da8b5214b2", "call_8006bf6f8d294e71bc9f1bd5"},
        "两个 call_ 标识均指向实际检索调用，非工具名称。",
    )
    for turn in (4, 5, 6)
})
BASELINE_SUPPLEMENT = {
    ("dev-s01-009", 3): ("future", "search_code", "尚需用户授权的备选检索示例。"),
    ("dev-s01-011", 4): ("metadata", "table_schema_search", "正文提到删除未执行的工具提及。"),
    ("dev-s01-012", 4): ("metadata", "ID", "调用 ID 是审计记录字段。"),
    ("dev-s02-075", 6): ("metadata", "DS02-MULTI_TOOL_CHAIN-075-DETAIL", "DETAIL 是文档查询键。"),
    ("dev-s02-147", 4): ("metadata", "ID", "调用 ID 是轨迹引用字段。"),
}


def baseline_supplement():
    events = read(HERE / "phase-a/verifier-events.json")
    supplemental = []
    for row in events:
        key = row["case_id"], row["turn"]
        if key not in BASELINE_SUPPLEMENT:
            continue
        kind, tool, note = BASELINE_SUPPLEMENT[key]
        assert row["verdict"] == "justified_rejection" and f"declare {tool} assertion in tool_claims" in row["missing"]
        names = {o["tool"] for o in row["tool_events"]} | {c["tool_name"] for c in row["tool_claims"]}
        remaining = any(c.tool_name == tool for c in detect_tool_claims(row["final_answer"], names))
        supplemental.append(row | {"false_type": kind, "false_tools": [tool], "review_note": note,
                                   "residual_after_frozen_fix": remaining})
    assert len(supplemental) == len(BASELINE_SUPPLEMENT)
    initial = Counter(row["verdict"] for row in events)
    return {"total_rejection_events": len(events),
            "confirmed_false_positive": initial["confirmed_false_positive"] + len(supplemental),
            "justified_rejection": initial["justified_rejection"] - len(supplemental),
            "unresolved": initial["unresolved"],
            "future_false_events": sum(bool(row["future_false_tools"]) for row in events)
                                    + sum(row["false_type"] == "future" for row in supplemental),
            "supplemental_rows": supplemental}


def classify(events):
    result = []
    seen = set()
    for row in events:
        key = row["case_id"], row["turn"]
        declared = {m.split()[1] for m in row["missing"] if m.startswith("declare ")}
        detections = {d["tool"] for d in row.get("detections", [])}
        kind, false_tools, note = CONFIRMED.get(key, (None, set(), None))
        if kind:
            assert false_tools <= declared & detections and row.get("exchange"), key
            if kind == "source":
                assert not any(o["tool"] == "run_build" for o in row["tool_events"]), key
            seen.add(key)
            verdict = "confirmed_false_positive"
        elif row.get("exchange") and declared <= detections and set(row["codes"]) == set(row.get("replay_codes", [])):
            verdict = "justified_rejection"
            note = "按实际执行陈述、声明绑定或证据规则复现。"
        else:
            verdict = "unresolved"
            note = "脱敏轨迹与模型回包无法完整复现历史拒绝细节。"
        result.append(row | {"verdict": verdict, "false_type": kind, "false_tools": sorted(false_tools),
                             "review_note": note,
                             "other_undeclared_tools": sorted(declared - false_tools)})
    assert seen == set(CONFIRMED)
    counts = Counter(row["verdict"] for row in result)
    return {
        "scope": "one count per observed Verifier rejection event; advice, attributed statements and metadata",
        "total_rejection_events": len(result),
        "confirmed_false_positive": counts["confirmed_false_positive"],
        "justified_rejection": counts["justified_rejection"],
        "unresolved": counts["unresolved"],
        "future_false_events": sum(row["false_type"] == "future" for row in result),
        "attribution_false_events": sum(row["false_type"] == "source" for row in result),
        "metadata_false_events": sum(row["false_type"] == "metadata" for row in result),
        "rows": result,
    }


if __name__ == "__main__":
    result = classify(read(HERE / "dev-run-001-bailian-verifier-events.json"))
    save(HERE / "baseline-verifier-supplement.json", baseline_supplement())
    save(HERE / "online-verifier-review.json", result)
    print({k: v for k, v in result.items() if k != "rows"})

