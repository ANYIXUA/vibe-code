"""Render the single comparison report from recorded experiment evidence."""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SESSION = HERE / "arms/session-20261105"
REPORT = HERE / "P2-Flow-02-对照实验报告.md"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sec(value):
    return f"{value / 1000:.2f}" if isinstance(value, (int, float)) else "—"


def label(value):
    return {"PASS": "合同通过", "FAIL": "合同失败", "INVALID": "Harness Invalid",
            "pass": "Pass", "provisional_pass": "临时 Pass", "fail": "Fail",
            "invalid": "Invalid", "human_review_required": "待人工"}.get(value, str(value))


def main():
    c = read(HERE / "comparison.json")
    original = read(ROOT / "reports/p2-flow-01/baseline/evaluation.json")
    frozen_by_id = {r["case_id"]: r for r in original["runs"]}
    historical_traces = {r["case_id"]: (r.get("embedded_trace") or read(ROOT / r["trace_path"]))
                         for r in original["runs"]}
    a, b = c["arms"]["control"]["summary"], c["arms"]["improved"]["summary"]
    env_a = read(SESSION / "A_control/environment.json")
    env_b = read(SESSION / "B_improved/environment.json")
    continuation = read(SESSION / "continuation.json")
    prereg = read(HERE / "preregistration.json")
    lock = read(HERE / "lock/catalog.lock.json")
    times = [r["duration_ms"] for r in original["runs"]]
    historical_timing = {"mean": sum(times) / len(times), "p95": sorted(times)[math.ceil(.95 * len(times)) - 1]}
    htools = original["aggregates"]["tools"]
    hgrades = [r["grade_recomputed"] for r in original["runs"]]
    h_mismatch = Counter(reason for g in hgrades for reason in g["fixture_mismatch_reasons"])
    h_missing = sum(f.startswith("missing_required_tool:") for g in hgrades for f in g["failures"])
    h_verifier = sum(len(g["verifier_rejection_reason_codes"]) for g in hgrades)
    h_protocol_events = sum(e.get("event") == "model_output_rejected"
        for t in historical_traces.values() for e in t.get("event_records", []))
    h_protocol_stops = sum(t["stop_reason"] in {"invalid_model_output", "model_protocol_correction_exhausted"}
        for t in historical_traces.values())
    h_successful_observations = sum(o.get("status") in {"success", "succeeded"}
        for t in historical_traces.values() for o in t.get("observation_records", []))
    historical_contract = c["inputs"]["frozen_baseline_summary"]["contract_verdicts"]
    history_delta = {
        "status": "descriptive_only_not_comparable_for_causal_or_semantic_delta",
        "contract_pass": b["contract_verdicts"]["pass"] - historical_contract["pass"],
        "contract_fail": b["contract_verdicts"]["fail"] - historical_contract["fail"],
        "invalid_harness": b["contract_verdicts"]["invalid_harness"] - historical_contract["invalid_harness"],
        "arguments_mismatch_calls": b["tools"]["arguments_mismatch_calls"] - h_mismatch["arguments_mismatch"],
        "missing_required_tool_entries": b["tools"]["missing_required_tool_entries"] - h_missing,
        "tools_attempted": b["tools"]["attempted"] - htools["attempted_calls"],
        "tools_executed": b["tools"]["executed"] - htools["executed_calls"],
        "successful_observations": b["tools"]["successful_observations"] - h_successful_observations,
        "protocol_rejected_events": b["protocol"]["model_output_rejected_events"] - h_protocol_events,
        "verifier_reason_codes": b["verifier"]["rejection_codes_total"] - h_verifier,
        "mean_duration_ms": b["latency_ms"]["mean"] - historical_timing["mean"],
        "p95_duration_ms": b["latency_ms"]["p95"] - historical_timing["p95"],
        "semantic_delta": None,
        "paired": [],
    }
    for row in c["paired"]:
        h = row["frozen_baseline_contract"]
        v = row["improved"]["verdict"]
        change = ("unchanged" if h == v else "improved" if h != "PASS" and v == "PASS"
                  else "degraded" if h == "PASS" and v != "PASS" else "changed_within_non_pass")
        history_delta["paired"].append({"case_id": row["case_id"], "historical_contract": h,
            "historical_semantic": row["frozen_baseline_semantic"], "improved_contract": v,
            "change": change, "historical_duration_ms": frozen_by_id[row["case_id"]]["duration_ms"],
            "improved_duration_ms": row["improved"]["duration_ms"],
            "historical_trace": frozen_by_id[row["case_id"]].get("trace_path"),
            "historical_tools_attempted": list(historical_traces[row["case_id"]]["attempted_tools"]),
            "historical_tools_executed": list(historical_traces[row["case_id"]]["executed_tools"]),
            "historical_unmatched_calls": frozen_by_id[row["case_id"]]["grade_recomputed"]["fixture_unmatched_calls"],
            "historical_protocol_errors": sum(e.get("event") == "model_output_rejected"
                for e in historical_traces[row["case_id"]].get("event_records", [])),
            "historical_verifier_codes": frozen_by_id[row["case_id"]]["grade_recomputed"]["verifier_rejection_reason_codes"],
            "improved": row["improved"]})
    history_path = HERE / "historical-delta.json"
    with history_path.open("w", encoding="utf-8") as stream:
        json.dump(history_delta, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    diff = subprocess.check_output(["git", "diff", "--binary", "bea6ca2", "fe16052"], cwd=ROOT)
    (HERE / "improved.patch").write_bytes(diff)
    lines = [
        "# P2-Flow-02｜Baseline vs Improved Development 对照实验", "",
        "- 日期：2026-11-05（Asia/Shanghai）",
        f"- 本轮预注册诊断判定：**`{c['decision']}`**。业务语义 Delta：**`not_comparable`**；正式成功率：**`not_measured`**。",
        f"- 实测：参数不匹配 {a['tools']['arguments_mismatch_calls']}→{b['tools']['arguments_mismatch_calls']}，缺少必需工具项 {a['tools']['missing_required_tool_entries']}→{b['tools']['missing_required_tool_entries']}，合同通过 {a['contract_verdicts']['pass']}→{b['contract_verdicts']['pass']}；4 案改善、4 案退化，超过退化上限 1。平均耗时增加 {(b['latency_ms']['mean'] / a['latency_ms']['mean'] - 1) * 100:.1f}%。",
        "- 仅一项改进：Tool Calling 结构化字面量参数保真。未批准任何 Gold，未使用 Holdout。",
        "- 28 案 × 2 组，单次运行；下列“合同通过”只是同一 scorer 的确定性诊断，不能当作业务语义 Pass。", "",
        "## 1. 基线、续跑与版本", "",
        "直接复用 P2-Flow-01 的 28 条自然轨迹及归档裁决：Pass 6 / Fail 8 / Invalid 6 / 待人工 8，未重复历史审计或重写历史结果。019/020 是脚本网关探针，继续排除。",
        "开始时已有一组未完成的 P2-Flow-02 产物：锁、预注册、独立改进提交及旧 Control 28 案；Improved 无运行结果。旧 Control 与本轮相隔约 12 小时，原样保留为旁证，不择优使用。本轮在读取新结果前记录 continuation.json，另跑同期 A→B 一对。新增 A 是控制当前模型与机器环境所需的对照，不替代冻结历史 Baseline。", "",
        "| 版本 | 代码 | 原始结果 |",
        "|---|---|---|",
        "| 冻结历史 H | `bea6ca229129652f139e30c14a86dc6943f59261` | [P2-Flow-01 evaluation](../p2-flow-01/baseline/evaluation.json) |",
        "| 同期 Control A | `bea6ca229129652f139e30c14a86dc6943f59261`，独立干净 worktree | [A evaluation](arms/session-20261105/A_control/run/evaluation.json) |",
        "| Improved B | `fe1605256c728f7d613af332755a78be0dbf7a73`，分支 `codex/p2-flow-02-improved-20261105` | [B evaluation](arms/session-20261105/B_improved/run/evaluation.json) |", "",
        "时序偏差：原 preregistration.json 自报 `2026-11-05T01:02:00+00:00`，文件创建/修改为 `2026-11-04T17:04:23Z`，改进提交为 `2026-11-04T17:05:59Z`。这相差 8 小时，不能认证原始预注册时序，也未修改时间戳。[本轮续跑登记](arms/session-20261105/continuation.json)在新 A/B 运行前冻结原假设、阈值和版本；本轮未修改改进实现，未据输出调参。", "",
        "## 2. Catalog 显式锁定", "",
        "默认 `tests/fixtures/agent_e2e_cases.v1.json` 仍含 008/010/029，未被覆盖。评测入口通过显式 `--catalog` 使用从冻结候选投影的 `p2-gold-06-r1` 自然 28 案集合，含 031/032/033。", "",
        f"- Catalog SHA-256：`{lock['locked_catalog']['sha256']}`。",
        f"- Rubric 快照 SHA-256：`{lock['rubric_snapshot']['sha256']}`。",
        f"- 案例顺序：`{', '.join(lock['case_set']['case_ids'])}`。",
        "- [Catalog 与逐案内容/Fixture 摘要锁](lock/catalog.lock.json)、[锁定 Catalog](lock/catalog.natural28.p2-gold-06-r1.json)。",
        "- Development/pending_review 28；正式 approved 0，Holdout 0。两个脚本探针不计入配对。", "",
        "## 3. 单一假设、范围与验收", "",
        "假设：在模型可见的工具定义与参数 Schema 旁明确要求原样传递结构化字面量，不去转义、不展开成符号常量，可减少参数不匹配，增加匹配 Observation 和完成案例；Fixture、评分和案例提示均不变。原文及完整验收指标见 preregistration.json。", "",
        "依据是已确认模型失败 002/031 丢失正则转义，027 改写查询与错误码。改进只在 `app/services/codeagent_mcp_tools.py` 的模型可见工具描述及参数 Schema 增加通用原样传递约束（pattern/error_code/file_path/trace_id），没有案例 ID、Fixture 值或预期答案。附 [完整补丁](improved.patch)。不同时修改输出协议、Verifier 或工具结果一致性规则。", "",
        "预先设定 M1 参数不匹配 ≤2；M2 缺少必需工具项 ≤4。M3 合同通过 ≥20；M4 匹配执行比例增加；M5 协议错误、M6 Verifier 拒绝不增加；M7 平均与 P95 耗时不退化超过 20%。G1 原通过退化 ≤1，G2 Invalid 不增加，G3 未运行=0，G4 冻结输入一致。原登记的主判定只以 M1/M2 与 G1–G4 决定，M3–M7 作为次指标如实列出。", "",
        "## 4. 环境和可比性", "",
        f"- Python：`{env_a['python']['version']}`；`{env_a['python']['platform']}`。",
        f"- 依赖：`{json.dumps(continuation['dependencies'], ensure_ascii=False)}`。",
        f"- 模型：`{env_a['model_service']['tags'][0]['name']}`，digest `{env_a['model_service']['tags'][0]['digest']}`；Ollama `{env_a['model_service']['ollama_version']}`。",
        "- temperature=0，parallel_tool_calls=false，未发送 seed；每模型请求 45s，Runtime 60s，repeat=1。每案使用隔离内存 SQLite 和冻结 FixtureMCP，真实本地模型生成决策。",
        "- 同期 A 后立即 B；相同案例顺序、Fixture、scorer v5、Python、推理参数及非处理源文件；各组均记录运行前后环境。",
        f"- 输入/完整性门禁 G4：`{c['guardrails']['G4_frozen_inputs']['ok']}`；未运行门禁 G3：`{c['guardrails']['G3_not_run']['ok']}`。",
        "- 历史 H 的文档记载发送 seed=42，而当前本地模型适配器没有 seed；加上非同期执行与历史语义审查差异，H→B 只给观察到的诊断差异，因果/语义 Delta 标记 not_comparable。A→B 为本轮同配置的配对诊断比较。",
        "- 单次顺序实验不能排除模型随机性、缓存、预热和系统负载的影响；耗时为墙钟观察值，不能推导稳定加速或显著性。", "",
        "## 5. 配对结果与真实 Delta", "",
        "### 5.1 确定性诊断（非业务语义成功率）", "",
        "| 指标 | 冻结 H | 同期 A | Improved B | B−A |", "|---|---:|---:|---:|---:|",
    ]
    def row(title, h, av, bv):
        delta = bv - av if isinstance(av, (int, float)) and isinstance(bv, (int, float)) else "—"
        lines.append(f"| {title} | {h} | {av} | {bv} | {delta} |")
    for key, title in (("pass", "合同通过"), ("fail", "合同失败"), ("invalid_harness", "Harness Invalid")):
        row(title, historical_contract[key], a["contract_verdicts"][key], b["contract_verdicts"][key])
    row("参数不匹配调用", h_mismatch["arguments_mismatch"], a["tools"]["arguments_mismatch_calls"], b["tools"]["arguments_mismatch_calls"])
    row("缺少必需工具项", h_missing, a["tools"]["missing_required_tool_entries"], b["tools"]["missing_required_tool_entries"])
    row("尝试工具调用", htools["attempted_calls"], a["tools"]["attempted"], b["tools"]["attempted"])
    row("到达 FixtureMCP", htools["executed_calls"], a["tools"]["executed"], b["tools"]["executed"])
    row("Fixture 匹配调用", htools["executed_calls"] - sum(g["fixture_unmatched_calls"] for g in hgrades), a["tools"]["matched"], b["tools"]["matched"])
    row("成功 Observation", h_successful_observations, a["tools"]["successful_observations"], b["tools"]["successful_observations"])
    row("Fixture 未匹配调用", sum(g["fixture_unmatched_calls"] for g in hgrades), a["tools"]["fixture_unmatched_calls"], b["tools"]["fixture_unmatched_calls"])
    row("模型输出被拒事件", h_protocol_events, a["protocol"]["model_output_rejected_events"], b["protocol"]["model_output_rejected_events"])
    row("协议错误终止案例", h_protocol_stops, a["protocol"]["runs_with_protocol_stop"], b["protocol"]["runs_with_protocol_stop"])
    row("发生 Verifier 拒绝案例", sum(bool(g["verifier_rejection_reason_codes"]) for g in hgrades), a["verifier"]["runs_with_rejection"], b["verifier"]["runs_with_rejection"])
    row("Verifier 原因码合计", h_verifier, a["verifier"]["rejection_codes_total"], b["verifier"]["rejection_codes_total"])
    for key, title in (("mean", "平均墙钟 s"), ("p95", "P95 墙钟 s")):
        lines.append(f"| {title} | {sec(historical_timing[key])} | {sec(a['latency_ms'][key])} | {sec(b['latency_ms'][key])} | {sec(b['latency_ms'][key] - a['latency_ms'][key])} |")
    lines += ["", "P95 使用 nearest-rank（ceil(0.95×28)，排序第 27 项），三组同算法。Fixture 匹配数包含预期 failed/blocked 回包，不能等同工具成功；成功 Observation 仅数 success/succeeded。协议终止只含 invalid_model_output/model_protocol_correction_exhausted，Verifier 纠错耗尽不算协议错误。Verifier 原因码合计按每案去重后的码数求和，不等于拒绝事件数。", "",
              f"- A 工具匹配率：{a['tools']['matched']}/{a['tools']['attempted']}；B：{b['tools']['matched']}/{b['tools']['attempted']}（工具调用诊断，非案例成功率）。",
              f"- A 产品级预期失败/阻断：`{a['tools']['matched_product_failures']}`；B：`{b['tools']['matched_product_failures']}`。",
              f"- A 未匹配原因：`{a['tools']['fixture_unmatched_reasons']}`；B：`{b['tools']['fixture_unmatched_reasons']}`。",
              f"- A Verifier 拒绝码：`{a['verifier']['rejection_codes']}`；B：`{b['verifier']['rejection_codes']}`。", "",
              "### 5.2 四类业务裁决与分母", "",
              "| 口径 | Pass | Fail | Invalid | 待人工 |", "|---|---:|---:|---:|---:|",
              "| 冻结 H，原归档语义裁决 | 6 | 8 | 6 | 8 |"]
    for name, data in (("同期 A，新答案保守待审", a), ("Improved B，新答案保守待审", b)):
        four = data["four_way_conservative"]
        lines.append(f"| {name} | {four['pass']} | {four['fail']} | {four['invalid']} | {four['human_review_required']} |")
    lines += ["", "新答案没有重新完成语义盲审：合同通过全部列待人工，未签核为语义 Pass；确定性合同失败列 Fail，Harness Invalid 单列（这是诊断状态，不自动归因模型或评测器）。冻结历史的 002/027/031 虽为 Harness Invalid，但已有模型参数错误的语义 Fail 裁决，原裁决不变。故新旧四类业务裁决不能直接相减，语义 Delta=not_comparable；A/B 的合同诊断可以相减。", "",
              "28 只是锁定配对案例数；本报告不计算案例成功率。Invalid 与待人工没有混进成功率分母。正式 Gold 成功率、Verifier False Accept/False Reject 均 not_measured。", "",
              "原始 CLI 会自动输出 scorable_pass_rate_provisional，该字段只反映确定性 grader，尚未处理语义待审，本报告不采用该字段作为任务成功率；原始结果完整保留。", "",
              "### 5.3 逐案配对", "",
              "工具列=成功 Observation/尝试；协议列=模型输出被拒事件；V 列=该案去重拒绝码数。完整工具名、错误、原因码及轨迹位置在 comparison.json 和原始 evaluation 中。", "",
              "| Case | H 原裁决 | H 合同 | A 合同 | B 合同 | 工具 A→B | 协议 A→B | V A→B | 秒 A→B | 合同变化 |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for item in c["paired"]:
        aa, bb = item["control"], item["improved"]
        change = {"improved": "改善", "degraded": "退化", "unchanged": "无变化", "changed_within_non_pass": "非通过间变化"}[item["change"]]
        lines.append(f"| {item['case_id']} | {label(item['frozen_baseline_semantic'])} | {label(item['frozen_baseline_contract'])} | {label(aa['verdict'])} | {label(bb['verdict'])} | {aa['successful_observations']}/{len(aa['tools_attempted'])}→{bb['successful_observations']}/{len(bb['tools_attempted'])} | {aa['protocol_errors']}→{bb['protocol_errors']} | {len(aa['verifier_codes'])}→{len(bb['verifier_codes'])} | {sec(aa['duration_ms'])}→{sec(bb['duration_ms'])} | {change} |")
    lines += ["", "### 5.4 改善、退化、无变化", ""]
    for key, title in (("improved", "A→B 合同改善"), ("degraded", "A→B 合同退化"), ("unchanged", "A→B 合同无变化"), ("changed_within_non_pass", "非通过状态间变化"), ("tool_unmatched_reduced", "未匹配工具调用减少"), ("tool_unmatched_increased", "未匹配工具调用增加")):
        lines.append(f"- {title}（{len(c['case_changes'][key])}）：`{', '.join(c['case_changes'][key]) or '无'}`。")
    for key, title in (("improved", "H→B 合同观察改善"), ("degraded", "H→B 合同观察退化")):
        ids = [r["case_id"] for r in history_delta["paired"] if r["change"] == key]
        lines.append(f"- {title}：`{', '.join(ids) or '无'}`；非同期，仅描述，不归因处理效应。")
    lines += ["", f"H→B 合同通过数量观察差：{history_delta['contract_pass']:+d}；参数不匹配调用差：{history_delta['arguments_mismatch_calls']:+d}；缺少必需工具项差：{history_delta['missing_required_tool_entries']:+d}。完整逐案 H→B 见 [historical-delta.json](historical-delta.json)。", "",
              "## 6. 预注册验收与结论", "",
              "| 指标/门禁 | 实测 A→B | 目标 | 是否满足 |", "|---|---|---|---|"]
    for key, metric in c["metrics"].items():
        if key == "M7_latency":
            observed = f"平均 {sec(metric['control_mean_ms'])}→{sec(metric['improved_mean_ms'])}s（+{(metric['mean_ratio']-1)*100:.1f}%）；P95 {sec(metric['control_p95_ms'])}→{sec(metric['improved_p95_ms'])}s（{(metric['p95_ratio']-1)*100:.1f}%）"
        elif key == "M4_matched_execution_rate":
            observed = f"{metric['control'] * 100:.2f}%→{metric['improved'] * 100:.2f}%（工具调用口径）"
        else:
            observed = f"{metric['control']}→{metric['improved']}"
        lines.append(f"| {key} | {observed} | {metric['target']} | {metric['met']} |")
    for key, gate in c["guardrails"].items():
        observed = (str(gate['observed']) if 'observed' in gate else
                    f"{gate['control']}→{gate['improved']}" if 'control' in gate else
                    "Catalog、模型、非处理源码及运行前后环境一致；394 项文件未变")
        target = {"G1_degraded_passes": "≤1", "G2_invalid_count": "不增加", "G3_not_run": "两组均为 0", "G4_frozen_inputs": "相同"}[key]
        lines.append(f"| {key} | {observed} | {target} | {gate['ok']} |")
    lines += ["", "目标案例解释：002 的参数未匹配消失并完成；027 的 error_code_query 已匹配，但正则参数仍未匹配，仍为 Harness Invalid；031 的两个工具已匹配，但最终以 invalid_model_output 结束，因此仅从 Harness Invalid 变为合同失败。新增退化 015 出现正则参数不匹配及两个未声明工具调用。这表明局部参数改善没有转化为净合同通过增长。", "",
              f"按原登记决策规则，本轮结果为 **{c['decision']}**：M2 未达标且 G1 超限；协议错误与平均耗时次指标也未达标。这只评价所选参数保真方向的 Development 诊断目标；语义改善未测得，不能宣称 Agent 真实任务成功率提高。未基于本轮结果继续调参或尝试第二方向。", "",
              "## 7. 验证与原始证据定位", "",
              "- 75 项定向检查通过：[tests.log](arms/session-20261105/tests.log)，包含新增参数契约、MCP 工具、E2E Schema/grader、本地模型适配与工具协议解析。",
              "- 从 56 条原始轨迹独立重建 E2ETrace，再调用同一 grader；56/56 与记录 grade 相同。锁定 Catalog 与冻结候选投影逐案完全一致；[独立验证记录](verification.json)。",
              f"- 冻结输入/历史文件共 {c['guardrails']['G4_frozen_inputs']['preserved_files']['checked_files']} 项 SHA-256 前后核对，不一致 {len(c['guardrails']['G4_frozen_inputs']['preserved_files']['mismatches'])} 项；[完整性结果](arms/session-20261105/integrity.after.json)。",
              "- [预注册](preregistration.json)、[本轮续跑登记及输入摘要](arms/session-20261105/continuation.json)、[机器可读配对结果](comparison.json)。",
              "- A：[运行前环境](arms/session-20261105/A_control/environment.json)、[运行后环境](arms/session-20261105/A_control/environment.after.json)、[精确调用命令](arms/session-20261105/A_control/invocation.json)、[原始轨迹目录](arms/session-20261105/A_control/run/traces)。",
              "- B：[运行前环境](arms/session-20261105/B_improved/environment.json)、[运行后环境](arms/session-20261105/B_improved/environment.after.json)、[精确调用命令](arms/session-20261105/B_improved/invocation.json)、[原始轨迹目录](arms/session-20261105/B_improved/run/traces)。",
              "- [既有 Control（保留，不参加主对照）](arms/A_control/run/evaluation.json)、[运行器](run_experiment.py)、[配对计算](compare_arms.py)、[报告生成器](render_report.py)、[产物摘要清单](manifest.sha256)。",
              "- Fixture、旧 Catalog、历史轨迹、Gold 预期答案均未改；工作区进入任务前的 review JSONL 改动保持原状；无 Gold 自动批准或 Holdout 调参。", ""]
    with REPORT.open("w", encoding="utf-8") as stream:
        stream.write("\n".join(lines))
    entries = [f"{sha(p)}  {p.relative_to(ROOT).as_posix()}" for p in sorted(HERE.rglob("*"))
               if p.is_file() and p.name != "manifest.sha256" and "__pycache__" not in p.parts]
    (HERE / "manifest.sha256").write_text("\n".join(entries) + "\n", encoding="utf-8")
    print(json.dumps({"report": str(REPORT), "decision": c["decision"], "artifacts": len(entries)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
