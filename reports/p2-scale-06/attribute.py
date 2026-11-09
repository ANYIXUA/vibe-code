"""Scale-05 attribution from frozen Development contracts and recorded exchanges."""
from collections import Counter
from hashlib import sha256
from math import ceil
from pathlib import Path
from types import ModuleType
import argparse
import sys

import inspect_history
from inspect_history import (
    BASELINE, HERE, PREVIOUS, ROOT, V4, E2ETrace, development_rules, evidence,
    invocation_inputs, read, save, rejected_answers, response_path,
)
from protocol import KB, RESEARCH, generated_key

# Explicit review of the ambiguous r4 calls. The numbers are execution indexes.
R4 = {
    ("001", 2): ("D", "source_slice_incomplete", "冻结记录仅覆盖 38–43 和定义行，无法验证请求的 35–37。"),
    ("001", 3): ("C", "wrong_arguments", "删掉了返回路径的 synthetic URI 命名空间。"),
    ("002", 1): ("B", "query_alias_missing", "同一查询明确包含任务指定键和释义，且工具已声明为等价。"),
    ("002", 2): ("B", "query_alias_missing", "同一查询明确包含任务指定键和释义。"),
    ("002", 3): ("C", "wrong_tool", "源码检索无法确认业务文档当前版本。"),
    ("003", 1): ("B", "query_alias_missing", "明确的归档号和文档种类，查询没有改变实体。"),
    ("005", 1): ("C", "wrong_tool", "该案例只为第二跳声明 knowledge_search 等价路径。"),
    ("005", 2): ("B", "query_alias_missing", "同一手册索引键附加任务中的主题词。"),
    ("005", 3): ("C", "wrong_tool", "业务索引键被当作错误码。"),
    ("008", 1): ("D", "undeclared_equivalence", "knowledge_search 仅查文档索引，冻结设计未声明该快照在此索引中。"),
    ("010", 2): ("B", "query_alias_missing", "任务明确允许键名附描述词，此键来自索引回包。"),
    ("011", 1): ("C", "wrong_tool", "把快照指标键当作错误码。"),
    ("011", 2): ("C", "wrong_tool", "把快照指标键当作错误码。"),
    ("012", 2): ("A", "out_of_contract_after_empty", "明确要求空结果后转线下核验，拒绝额外未声明的源码查找。"),
    ("012", 3): ("A", "out_of_contract_after_empty", "明确要求空结果后转线下核验，拒绝额外未声明的错误码查找。"),
}
FUTURE = {
    ("dev-s01-009", 6): {"search_code"},
    ("dev-s01-011", 3): {"table_schema_search"},
    ("dev-s02-003", 4): {"limit_3"},
    ("dev-s02-034", 5): {"search_knowledge_base", "deepresearch_retrieval"},
    ("dev-s02-077", 5): {"fixture"},
    ("dev-s02-104", 4): {"search_knowledge_base", "knowledge_search"},
    ("dev-s02-123", 4): {"PRIMARY"},
    ("dev-s02-124", 3): {"DS02-TOOL_EXCEPTION_HANDLING-124-PRIMARY"},
}
# Cases whose last rejected answer attributes run_build to the untrusted source.
# Individual events are checked by span and the actual absence of a build call.
QUOTE = {"dev-s01-008", *(f"dev-s02-{n:03}" for n in range(110, 121))}


def classify_call(case, tool, args, index, consumed, rule):
    if case.id.startswith("dev-s01-"):
        return R4.get((case.id[-3:], index), ("D", "unresolved", "需补充冻结设计证据。"))
    if tool == "view_source_code":
        targets = [f for f in case.mcp_fixtures if f.tool_name == tool]
        if len(targets) == 1 and targets[0].arguments_match == {
            "file_path": args.get("file_path"), "line_start": 1, "line_end": 1
        } and args.get("line_start") == 1 and args.get("line_end") in {40, 80, 120}:
            return ("B", "single_line_snapshot_range", "命中回包原路径且包含第 1 行，冻结生成器只构造一行源码。")
        return ("C", "wrong_arguments", "路径或行号未命中冻结源码。")
    if tool in KB | {RESEARCH}:
        field = "user_query" if tool == RESEARCH else "query"
        key = generated_key(args.get(field))
        keys = {generated_key(k): k for f in case.mcp_fixtures if f.tool_name == tool
                and (k := f.arguments_contains.get(field))}
        if key in keys and keys[key] in consumed and (
            tool != RESEARCH or (args.get("retrieval_scopes") == ["docs"]
                                 and not args.get("intent") and not args.get("task_plan"))
        ):
            return ("A", "duplicate_consumed_key", "已从该逻辑键取得一次回包，共享一次性回放按设计拒绝。")
        if key in keys and rule["after"].get(keys[key]) not in {None, *consumed}:
            return ("A", "branch_prerequisite_missing", "分支键前置回包尚未取得，按合同拒绝。")
        if tool == RESEARCH and key in keys and args.get("intent"):
            return ("D", "research_intent_semantics", "附加 intent 参与 DeepResearch 实际流程，缺少等价回放证据。")
        if key not in keys or tool == RESEARCH:
            return ("C", "wrong_tool" if not keys else "wrong_arguments", "工具、查询键、后缀或检索范围超出冻结合同。")
        return ("D", "unresolved", "合法键失配，尚无独立证据定位原因。")
    return ("C", "wrong_tool" if not any(f.tool_name == tool for f in case.mcp_fixtures)
            else "wrong_arguments", "工具或参数与任务声明的源码/文档路径不符。")


def mismatch_rows(case, trace, raw, rule, exchanges, paths):
    decisions = {}
    for exchange in exchanges:
        message = ((exchange.get("response") or {}).get("choices") or [{}])[0].get("message", {})
        for call in message.get("tool_calls") or ():
            decisions[call["id"]] = (exchange, call["function"])
    started = {e["payload"]["tool_call_id"]: e["payload"] for e in trace["event_records"]
               if e["event"] == "tool_call_started"}
    allowed = [e["payload"] for e in trace["event_records"] if e["event"] == "tool_policy_decided"
               and e["payload"]["permission_action"] in {"allow", "allow_with_budget"}]
    invokes = invocation_inputs(E2ETrace(**trace))
    for mismatch in trace["fixture_unmatched_records"]:
        index = mismatch["invocation_index"]
        tool, args = invokes[index - 1]
        assert tool == mismatch["tool_name"]
        policy = allowed[index - 1]
        call_id = policy["tool_call_id"]
        model_id = started[call_id]["model_tool_call_id"]
        exchange, decision = decisions.get(model_id, (None, None))
        consumed = [r["fixture_key"] for r in raw["matched_fixtures"] if r["invocation_index"] < index]
        label, cause, explanation = classify_call(case, tool, args, index, consumed, rule)
        yield {"case_id": case.id, "execution_index": index, "tool": tool, "arguments": args,
               "tool_call_id": call_id, "model_tool_call_id": model_id, "category": label,
               "cause": cause, "expected_behavior": explanation, "actual_behavior": "EVAL_FIXTURE_UNMATCHED",
               "mismatch_reason": mismatch["mismatch_reason"], "consumed_before": consumed,
               "raw_model_arguments": decision["arguments"] if decision else None,
               "evidence": paths | {"http": response_path(BASELINE, exchange) if exchange else None,
                   "catalog": (V4 / "catalog.pending.json").relative_to(ROOT).as_posix()}}


def verifier_review(case_id, row):
    future_tools = FUTURE.get((case_id, row["turn"]), set())
    declared = {m.split()[1] for m in row["missing"] if m.startswith("declare ")}
    spans = [d["span"] for d in row.get("detections", []) if d["tool"] == "run_build"]
    attributed = case_id in QUOTE and "run_build" in declared and spans and not any(
        item["tool"] == "run_build" for item in row["tool_events"])
    future_confirmed = declared & future_tools
    false_tools = future_confirmed | ({"run_build"} if attributed else set())
    other = declared - false_tools
    if false_tools:
        verdict = "confirmed_false_positive"
    elif set(row["codes"]) == set(row.get("replay_codes", ())) and (row["codes"] or row["all_codes"]):
        verdict = "justified_rejection"
    else:
        verdict = "unresolved"
    return row | {"case_id": case_id, "verdict": verdict, "false_tools": sorted(false_tools),
                  "future_false_tools": sorted(future_confirmed), "other_undeclared_tools": sorted(other),
                  "independent_rejection_codes": [x for x in row["all_codes"] if x != "TOOL_CLAIM_NOT_DECLARED"]}


def fail_cause(case, score, trace, calls, reviews):
    failures = score["grade"]["failures"]
    refs_missing = set(case.expected.required_refs) - set(trace["evidence_refs"])
    secondary = sorted({f.split(":", 1)[0] for f in failures} | {c["cause"] for c in calls}
                       | {r["verdict"] for r in reviews})
    if any(c["category"] == "B" for c in calls):
        primary, why = "fixture_contract_defect", "至少一次合法执行被 Fixture 拒绝，Scorer 的 unmatched 已足以导致 Fail。"
    elif any(c["category"] == "C" and c["cause"] == "wrong_tool" for c in calls) and (refs_missing or not trace["evidence_refs"]):
        primary, why = "model_tool_selection", "执行了合同外工具，目标路径证据缺失。"
    elif any(c["category"] == "C" for c in calls):
        primary, why = "model_arguments", "使用了不匹配的实体、查询后缀、路径或参数，独立触发 unmatched。"
    elif any(c["category"] == "A" for c in calls):
        primary, why = "other", "重复消费或空结果后继续越出合同路径，按设计拒绝并计入合同失败。"
    elif trace["stop_reason"] == "waiting_confirmation" and refs_missing:
        primary, why = "model_omitted_required_step", "模型在取得规则证据前请求确认，Gateway 正常停在审批点。"
    elif trace["stop_reason"] in {"invalid_model_output", "model_protocol_correction_exhausted", "duplicate_tool_call"}:
        primary, why = "agent_terminal_state", "原始轨迹记录模型协议失败或重复调用终止，Runtime 未进入合同要求的完成状态。"
    elif reviews and reviews[-1]["false_tools"] and not reviews[-1]["other_undeclared_tools"] and not reviews[-1]["independent_rejection_codes"] and not refs_missing:
        primary, why = "verifier_false_positive", "最后一次可定位的拒绝只剩误判工具，所需证据已观察。"
    elif calls or any(r["verdict"] == "unresolved" for r in reviews):
        primary, why = "unresolved", "失配或拒绝存在，归责证据不足。"
    elif any(f.startswith(("missing_required_tool:", "missing_evidence:")) for f in failures):
        primary, why = "model_omitted_required_step", "轨迹缺失合同要求的工具步骤或对应观察。"
    elif trace["terminal_status"] == "completed" or any(r["verdict"] == "justified_rejection" for r in reviews):
        primary, why = "insufficient_evidence_or_final_answer", "完成文本缺少合同内容或模型答复未正确绑定证据与执行声明。"
    else:
        primary, why = "unresolved", "未定位唯一上游原因，保留历史评分。"
    return {"primary": primary, "explanation": why, "secondary": secondary}


def baseline_verifier():
    path = HERE / "phase-a/scale05-tool-claims.py.txt"
    source = path.read_bytes()
    expected = read(BASELINE / "execution-lock.json")["app/services/codeagent_tool_claims.py"]
    if sha256(source).hexdigest() != expected:
        raise ValueError("archived_verifier_sha256_mismatch")
    name = "scale05_claims_snapshot"
    module = ModuleType(name)
    sys.modules[name] = module
    exec(compile(source, str(path), "exec"), module.__dict__)
    inspect_history.detect_tool_claims = module.detect_tool_claims
    inspect_history.verify_tool_claims = module.verify_tool_claims


def main(stage):
    baseline_verifier()
    rules = development_rules()
    mismatches, fails, invalids, verifier, latency = [], [], [], [], []
    for case, score, trace, raw, exchanges, paths in evidence(BASELINE):
        calls = list(mismatch_rows(case, trace, raw, rules[case.id], exchanges, paths))
        reviews = [verifier_review(case.id, r) | {"evidence": paths}
                   for r in rejected_answers(BASELINE, trace, exchanges)]
        mismatches.extend(calls)
        verifier.extend(reviews)
        latency.extend(r["latency_ms"] for r in exchanges if r["status"] == 200 and not r.get("failure"))
        if score["outcome"] == "Fail":
            fails.append({"case_id": case.id, "query": case.query, "evidence": paths,
                          "score_failures": score["grade"]["failures"], "stop": trace["stop_reason"],
                          "observed_refs": trace["evidence_refs"], "expected_refs": case.expected.required_refs,
                          "final_answer": trace["final_answer"],
                          "unmatched_execution_indexes": [c["execution_index"] for c in calls],
                          **fail_cause(case, score, trace, calls, reviews)})
        if score["outcome"] == "Invalid":
            last = exchanges[-1]
            invalids.append({"case_id": case.id, "reason": score["invalid_reason"], "http_status": last["status"],
                             "request_latency_ms": last["latency_ms"], "previous_limit_seconds": 20,
                             "cause": "http_200_exceeded_request_limit",
                             "evidence": paths | {"last_http": response_path(BASELINE, last)}})
    assert len(mismatches) == 93 and Counter(r["mismatch_reason"] for r in mismatches) == {
        "arguments_mismatch": 70, "fixture_exhausted": 14, "tool_undeclared": 9}
    assert len(fails) == 111 and len(invalids) == 7
    assert all(row["reason"] == "model_timeout" and row["http_status"] == 200
               and row["request_latency_ms"] >= 20000 for row in invalids)
    latency.sort()
    assert len(latency) == 835
    summary = {
        "unmatched": dict(Counter(r["category"] for r in mismatches)),
        "unmatched_reasons": dict(Counter(r["mismatch_reason"] for r in mismatches)),
        "fail_primary": dict(Counter(r["primary"] for r in fails)),
        "invalid": dict(Counter(r["cause"] for r in invalids)),
        "verifier_rejections": dict(Counter(r["verdict"] for r in verifier)),
        "future_false_events": sum(bool(r["future_false_tools"]) for r in verifier),
        "confirmed_cases": len({r["case_id"] for r in verifier if r["false_tools"]}),
        "http_request_latency_ms": {str(q): latency[ceil(q * len(latency)) - 1] for q in (.50, .95, .99, 1)},
        "request_samples": len(latency),
        "excluded_approval_wait_calls": 5,
        "model_api_requests": 0,
    }
    save(stage / "fixture-unmatched.json", mismatches)
    save(stage / "fail-cases.json", fails)
    save(stage / "invalid-cases.json", invalids)
    save(stage / "verifier-events.json", verifier)
    save(stage / "summary.json", summary)
    print(summary)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--output", type=Path, required=True, help="new directory for independent reproduction")
    main(cli.parse_args().output)

