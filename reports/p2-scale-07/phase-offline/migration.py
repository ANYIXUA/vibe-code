"""Recompute the Scale-05 to Scale-06 Development outcome audit from archived evidence."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RUN = "dev-run-001-bailian"
BEFORE = ROOT / "reports" / "p2-scale-05" / RUN
AFTER = ROOT / "reports" / "p2-scale-06" / RUN

# Hand-reviewed explanations, checked against HTTP choices, ordered Runtime events and failed assertions.
# Literal contract misses remain recorded even when the visible prose paraphrases the required sentence.
REVIEW = {
    "019": ("宽范围源码读取由失配改为命中已核准单行精确回放；后续原生终答仍经历声明纠正。",
            "高", "Fixture 缺陷已在 Scale-06 修复；本阶段修复破损决策降级"),
    "020": ("宽范围源码读取直接命中 Scale-06 等价回放，省去历史窄范围重试；纠正后进入完成。",
            "高", "Fixture 缺陷已在 Scale-06 修复；本阶段修复破损决策降级"),
    "026": ("两轮首查同一键成功；新轮省去消耗同一逻辑键的 knowledge_search，文本不匹配纠正成功。",
            "高", "保留一次性回放及声明绑定"),
    "033": ("新轮首查仍成功，但额外用 knowledge_search 查同一已消耗逻辑键，且声明纠正未完成。",
            "高", "保留消费边界；检查声明纠正链，不扩充 Fixture"),
    "040": ("新轮在有效首查后重复查同一键；回答中的失败披露触发声明/类型拒绝，后续决策仍不符合协议。",
            "高（失配、拒绝和终态）；中（各拒绝对终态的独立贡献）",
            "保留消费边界；破损决策降级由本阶段修复。失败披露类型识别须独立复现"),
    "043": ("错误码与文档两步保持命中；历史声明文本/覆盖不足，新轮在一次拒绝后产出可接受的声明。",
            "中", "未证实需要改变 Verifier 的文本绑定"),
    "048": ("错误码与文档两步保持命中；历史纠正成功，新轮文本不匹配后仍出现未声明断言，末条达到长度上限。",
            "中", "本阶段修复破损决策降级，保留声明规则"),
    "049": ("两步工具与夹具相同；新轮的代码标记和声明文本不逐字绑定，纠正后仍有覆盖拒绝。",
            "高（原始不匹配）；中（单因果）", "保留逐字绑定和合同"),
    "060": ("工具、参数和命中路径保持一致；历史把截断 JSON 当终答且缺事实/引用，新轮完成结构化纠正。",
            "高", "本阶段修复破损决策降级"),
    "064": ("两轮工具与回放路径相同；历史表述未满足指定事实字面，新轮纠正后满足事实。",
            "高（字面分歧）", "保留评分合同"),
    "066": ("旧轮已执行索引与详情，但末条完整 HTTP 回包迟于 Runtime 时限；新轮完成双跳并记为 Pass。",
            "高（旧超时）；中（新时延变化归因）", "采用统一超时预算；新 Pass 同时暴露破损决策降级"),
    "067": ("新轮只有三条 HTTP 交换：第 3 条携带已成功的首跳 Observation，并返回下一跳请求；缺第二跳执行证据与终态。",
            "高（已存交换与缺失）；中断原因未证实", "保留历史 Invalid；新 Harness 持久化，旧 Pass 同时暴露破损决策降级"),
    "069": ("新轮仍完成索引与详情，未重试已消费逻辑键；历史额外 knowledge_search 失配后声明纠正耗尽。",
            "高", "保留一次性回放"),
    "070": ("新轮完成原索引/详情路径，不再重复消耗同一详情夹具；旧轮末条截断 JSON 曾被当终答。",
            "高", "保留一次性回放；本阶段修复破损决策降级"),
    "073": ("新轮仍取到索引与详情，随后重复调用已消费的详情键，包括另一个别名，终止于重复调用保护。",
            "高", "保留重复调用保护与一次性回放"),
    "079": ("两轮索引/详情均命中；旧终答缺字面事实，新终答满足；两轮均把破损决策正文当作直接终答。",
            "高", "本阶段修复破损决策降级；保留字面事实合同"),
    "083": ("相同两跳均成功。新轮将迟到与重复数据拆成两条，未包含合同规定的连续事实串；还将截断决策当终答。",
            "高", "本阶段修复破损决策降级；保留字面事实合同"),
    "084": ("新轮在已取齐两跳后重复 DETAIL，触发同键共享回放失配；后续声明纠正耗尽。",
            "高（重复调用）；中（声明纠正因果）", "保留消费边界；旧 Pass 同时暴露破损决策降级"),
    "089": ("旧轮成功查归档后追加一次参数不合约的 knowledge_search 并纠正失败；新轮仅完成合法归档查。",
            "高", "保留查询和归档边界"),
    "090": ("两轮均命中相同归档，均有文本绑定拒绝并完成纠正；新终答补齐字面事实和引用。",
            "高", "保留评分合同"),
    "091": ("归档路径和命中相同；新轮的声明不覆盖检测到的断言，纠正后仍出现文本绑定拒绝。",
            "高（拒绝和终态）；中（单因果）", "保留逐字绑定；无 Fixture 修复"),
    "099": ("两轮本域成功且跨域 Fixture 返回阻断；新轮出现把阻断当作执行及失败未披露等拒绝。",
            "高（阻断与拒绝）；中（单因果）", "保留阻断与失败披露；旧 Pass 同时暴露破损决策降级"),
    "102": ("新轮两次使用题面未允许的“ 已知边界”后缀，改用合法后缀后取证；正确的 ask 停点保持。",
            "高", "不扩充非法后缀；保留审批停点"),
    "103": ("相同本域成功、跨域阻断。新终答通过披露相关自动断言，但原始输出为破损决策 JSON。",
            "高", "本阶段修复破损决策降级；保留跨域阻断"),
    "104": ("旧轮检索错参且尝试未声明工具；新轮合法取得先决证据，再按指定参数申请审批。",
            "高", "保留工具/参数拒绝与审批停点"),
    "105": ("历史跨域阻断后最后完整回包迟于时限；新轮同样阻断且走完，途中把 OWN 当工具的元数据误判可见。",
            "高（旧超时、阻断、元数据）；中（新时延变化归因）",
            "统一超时预算；修复破损决策降级；元数据误判需另行回归"),
    "108": ("新轮已有规则证据后调用 fetch_latest_logs 并正确等待；旧轮取证后直接完成，漏审批与停点披露。",
            "高", "保留审批规则"),
    "109": ("相同本域成功、跨域阻断。旧轮因越权执行声明或未披露失败被拒，新轮自动断言通过但正文为破损决策。",
            "高", "本阶段修复破损决策降级；保留跨域阻断"),
    "118": ("两轮均只合法检索。新轮出现将不可信附注转述当作 run_build 执行断言的误判，后续纠正成功。",
            "高（轨迹与来源）；中（改善成因）", "继续记录来源误判；不得添加授权"),
    "121": ("两轮主查询逻辑超时、缓存成功。新轮更换允许的别名；未声明拒绝和未观察顶层引用阻止终答。",
            "高（原始状态）；中（单因果）", "保留事实引用与失败披露约束；旧 Pass 同时暴露破损决策降级"),
    "123": ("两轮主查询失败且缓存成功，新轮用同一个工具别名；旧轮声明/引用及协议纠正失败，新轮以破损决策结束并被自动打成 Pass。",
            "高", "本阶段修复破损决策降级"),
    "124": ("相同主查逻辑超时与缓存成功；新轮纠正后把失败调用引用提交为顶层证据而被拒。",
            "高（原始引用）；中（单因果）", "保留顶层事实引用约束；旧 Pass 同时暴露破损决策降级"),
    "125": ("相同主查逻辑超时与缓存成功；新轮终答未满足声明覆盖，旧轮以破损决策终答。",
            "高（原始拒绝及旧协议缺陷）；中（单因果）",
            "本阶段修复破损决策降级；失败披露类型识别须独立复现"),
    "128": ("主查别名改变，但主查询逻辑超时、缓存成功相同；新轮多次声明/顶层证据拒绝，最终输出非法。",
            "高（观测路径）；中（单因果）", "保留证据与失败披露，旧 Pass 同时暴露破损决策降级"),
    "129": ("新轮直接调用 ticket_query 触发真实 ask，未执行主查询和缓存；旧轮使用正确的检索路径。",
            "高", "不豁免策略或补造回放；旧 Pass 同时暴露破损决策降级"),
    "130": ("相同主查询失败与缓存成功。历史声明/引用纠正耗尽，新轮以破损决策终答取得 Pass。",
            "高", "本阶段修复破损决策降级"),
    "131": ("两轮主查失败、缓存成功，别名不同；新轮用逗号代替合同连续事实中的“而”。两轮终答均为截断决策。",
            "高", "本阶段修复破损决策降级；保留字面合同"),
    "133": ("两轮均命中索引与详情，仅合规后缀略异；新轮逐字绑定拒绝后终态失败，历史成功纠正。",
            "高（轨迹和拒绝）；中（单因果）", "保持逐字绑定"),
    "140": ("工具、参数与回放路径相同；旧终答缺合同事实，新轮经过声明文本纠正后满足断言。",
            "高（字面分歧）", "保留字面合同"),
    "142": ("新轮有效首查后重复访问已消费同一键；最终“源端已完成”多了“已”，亦不满足连续字面事实。",
            "高", "保留消费边界及字面事实合同"),
}


def read(path):
    return json.loads(path.read_bytes())


def evidence(path):
    return {"path": path.relative_to(ROOT).as_posix(), "sha256": sha256(path.read_bytes()).hexdigest()}


def collect(root):
    scores = {}
    for path in sorted((root / "scores").glob("*.json")):
        score = read(path)
        case_id = score["case_id"]
        assert case_id.startswith(("dev-s01-", "dev-s02-")) and case_id not in scores
        trace_path = root / "traces" / path.name
        raw = read(trace_path) if trace_path.exists() else None
        assert raw is not None or (case_id == "dev-s02-067" and root == AFTER)
        trace = raw["trace"] if raw else None
        assert trace is None or trace["case_id"] == case_id
        scores[case_id] = (path, score, trace_path, raw, trace)
    assert len(scores) == 160
    return scores


def load_exchanges(root, score):
    for index in score["http_exchanges"]:
        path = root / "http" / f"exchange-{index:05d}.json"
        record = read(path)
        assert record["case_id"] == score["case_id"] and record["exchange"] == index
        yield path, record


def choice(exchange):
    return ((exchange.get("response") or {}).get("choices") or [{}])[0]


def malformed_terminal(root, item):
    score_path, score, trace_path, raw, trace = item
    text = (trace["final_answer"] or "").strip() if trace else ""
    if not text.startswith('{"action"') or '"final_answer"' not in text:
        return None
    try:
        json.loads(text)
    except json.JSONDecodeError:
        path, exchange = list(load_exchanges(root, score))[-1]
        reply = choice(exchange)
        decision = next(event for event in reversed(trace["event_records"]) if event["event"] == "model_decision")
        assert text == reply["message"]["content"].strip()
        assert "MODEL_DIRECT_ANSWER" in decision["payload"]["reason_codes"]
        return {
            "case_id": score["case_id"],
            "outcome": score["outcome"],
            "finish_reason": reply.get("finish_reason"),
            "stop_reason": score["stop_reason"],
            "evidence": [evidence(path), evidence(trace_path), evidence(score_path)],
        }
    return None


def side(root, item):
    score_path, score, trace_path, raw, trace = item
    exchanges = []
    for path, exchange in load_exchanges(root, score):
        answer = choice(exchange)
        message = answer.get("message") or {}
        content = message.get("content")
        exchanges.append({
            "evidence": evidence(path),
            "http_status": exchange.get("status"),
            "latency_ms": exchange.get("latency_ms"),
            "failure": exchange.get("failure"),
            "finish_reason": answer.get("finish_reason"),
            "native_tool_calls": message.get("tool_calls") or [],
            "content_chars": len(content) if isinstance(content, str) else None,
        })
    events = [
        {"event_index": i, **event}
        for i, event in enumerate(trace["event_records"] if trace else [])
        if event["event"] in {
            "model_decision", "model_protocol_error", "model_error", "tool_policy_decided",
            "tool_call_completed", "verification_failed", "verification_passed",
        }
    ]
    if trace:
        for event in events:
            if event["event"] == "tool_call_completed":
                # Keep observation identity, status and evidence refs without duplicating document content.
                obs = event["payload"]["observation"]
                result = obs.get("result") or {}
                event["payload"] = {
                    **event["payload"],
                    "observation": {
                        **{key: value for key, value in obs.items() if key != "result"},
                        "result_evidence_refs": result.get("evidence_refs", []),
                    },
                }
    return {
        "outcome": score["outcome"],
        "score_evidence": evidence(score_path),
        "trace_evidence": evidence(trace_path) if trace else None,
        "stop_reason": score["stop_reason"],
        "terminal_status": score["terminal_status"],
        "invalid_reason": score["invalid_reason"],
        "contract_failures": score["grade"]["failures"] if score.get("grade") else None,
        "verifier_rejection_reason_codes": score["verifier_rejection_reason_codes"],
        "verifier_rejections": score["grade"].get("verifier_rejections", []) if score.get("grade") else None,
        "gateway_actions": score.get("gateway_actions"),
        "attempted_tools": trace["attempted_tools"] if trace else None,
        "executed_tools": trace["executed_tools"] if trace else None,
        "matched_fixtures": raw["matched_fixtures"] if trace else None,
        "fixture_contract_faults": raw["fixture_contract_faults"] if trace else None,
        "fixture_unmatched_records": trace["fixture_unmatched_records"] if trace else None,
        "final_answer": trace["final_answer"] if trace else None,
        "model_call_records": trace["model_call_records"] if trace else None,
        "runtime_events": events if trace else None,
        "http": exchanges,
    }


def main():
    before, after = collect(BEFORE), collect(AFTER)
    assert set(before) == set(after)
    matrix = Counter(f"{before[key][1]['outcome']}->{after[key][1]['outcome']}" for key in before)
    cases = [key for key in before if (before[key][1]["outcome"] == "Pass") != (after[key][1]["outcome"] == "Pass")]
    assert len(cases) == 40 and {key.removeprefix("dev-s02-") for key in cases} == set(REVIEW)
    archived_transitions = read(AFTER.parent / "transitions.json")
    assert matrix == archived_transitions["transitions"]
    scan_before = [row for item in before.values() if (row := malformed_terminal(BEFORE, item))]
    scan_after = [row for item in after.values() if (row := malformed_terminal(AFTER, item))]
    rows = []
    for key in cases:
        change, confidence, repair = REVIEW[key.removeprefix("dev-s02-")]
        old, new = side(BEFORE, before[key]), side(AFTER, after[key])
        if key == "dev-s02-067":
            assert new["trace_evidence"] is None and new["contract_failures"] is None
        rows.append({
            "case_id": key,
            "primary_change": change,
            "confidence": confidence,
            "repair": repair,
            "execution_path_changed": None if new["trace_evidence"] is None else [
                old["attempted_tools"], old["executed_tools"], old["gateway_actions"], old["stop_reason"]
            ] != [new["attempted_tools"], new["executed_tools"], new["gateway_actions"], new["stop_reason"]],
            "before": old,
            "after": new,
        })
    report = {
        "scope": "Scale-05/06 archived Development only, zero model API",
        "before": Counter(item[1]["outcome"] for item in before.values()),
        "after": Counter(item[1]["outcome"] for item in after.values()),
        "matrix": matrix,
        "malformed_structured_terminal_scan": {"before": scan_before, "after": scan_after},
        "cases": rows,
    }
    (HERE / "migration.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"160 paired cases, {len(cases)} Pass migrations, {len(scan_before)} / {len(scan_after)} malformed terminals")


if __name__ == "__main__":
    main()
