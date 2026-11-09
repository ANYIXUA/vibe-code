"""Render the Chinese report from the completed audit and run artifacts."""
from inspect_history import HERE, read


PRIMARY = {
    "model_tool_selection": "模型工具选择错误",
    "model_arguments": "模型参数错误",
    "model_omitted_required_step": "模型遗漏必需步骤",
    "fixture_contract_defect": "Fixture 合同缺陷",
    "verifier_false_positive": "Verifier 误判",
    "agent_terminal_state": "Agent 终止状态错误",
    "insufficient_evidence_or_final_answer": "证据或最终回答错误",
    "other": "其他（重复消费或空结果后越出合同路径）",
    "unresolved": "unresolved",
}


def number(value, spec=".3f", suffix=""):
    return format(value, spec) + suffix if value is not None else "未实测"


def build():
    metrics = read(HERE / "metrics.json")
    change = read(HERE / "transitions.json")
    phase = read(HERE / "phase-a/summary.json")
    baseline, full = metrics["baseline"], metrics.get("development", {})
    baseline_review_path = HERE / "baseline-verifier-supplement.json"
    baseline_review = read(baseline_review_path) if baseline_review_path.is_file() else {}
    report = [
        "# P2-Scale-06 中文最终报告", "",
        "本轮以冻结的 160 条 Development 为边界，使用北京百炼 `deepseek-v4.1-flash-1017`。"
        "Pass 是自动合同判定，分母为 Pass + Fail。评测协议发生变化，新旧差异用于系统级诊断。", "",
        "## 新旧结果", "",
        "| 指标 | P2-Scale-05 | P2-Scale-06 |",
        "| --- | ---: | ---: |",
    ]
    for label, field in (("Pass", "Pass"), ("Fail", "Fail"), ("Invalid", "Invalid"),
                         ("可评分案例", "contract_pass_denominator")):
        report.append(f"| {label} | {baseline[field]} | {full.get(field, '未实测')} |")
    report.append(f"| 自动合同通过率 | 27.45% | {number(full.get('contract_pass_rate'), '.2%')} |")
    misses = full.get("tools", {}).get("fixture_mismatch")
    report.append(f"| Fixture unmatched | 93 | {sum(misses.values()) if misses is not None else '未实测'} |")
    verifier_path = HERE / "online-verifier-review.json"
    verdict = read(verifier_path) if verifier_path.is_file() else {}
    new_false = verdict.get("confirmed_false_positive")
    measured = f"{new_false}（未来态 {verdict['future_false_events']}）" if new_false is not None else "未实测"
    old_false = baseline_review.get("confirmed_false_positive", 48)
    old_future = baseline_review.get("future_false_events", 8)
    report.append(f"| Verifier 误判（拒绝事件） | {old_false}（未来态 {old_future}） | {measured} |")
    for label, stat, before in (("平均延迟", "mean", "17.982s"), ("P95", "p95", "38.426s")):
        ms = full.get("case_latency_ms", {}).get(stat)
        report.append(f"| {label} | {before} | {number(ms / 1000 if ms is not None else None, '.3f', 's')} |")
    report.extend(["", "## 阶段 A · 零模型成本归因", "",
        "- 93 次实际执行失配的 A / B / C / D 分布为 30 / 28 / 27 / 8。"
        "原始原因计数为参数不匹配 70、Fixture 耗尽 14、工具未声明 9。"
        "5 次审批等待属于未执行工具调用。"
        "[逐次参数、实际结果和原始证据](phase-a/fixture-unmatched.json)",
        "- 111 条 Fail 的互斥首要原因如下。次要原因、原评分和证据路径保存在逐案记录。",
        "", "| 首要失败原因 | 案例数 |", "| --- | ---: |",
        *[f"| {label} | {phase['fail_primary'].get(key, 0)} |" for key, label in PRIMARY.items()],
        "",
        "- 7 条 Invalid 均为历史 HTTP 200 回包晚于 20 秒请求上限。"
        "以 835 条请求时延按最近秩计算，P50 1.605s、P95 7.890s、P99 17.614s、最大 22.242s。"
        "[Invalid 逐案](phase-a/invalid-cases.json) · [Fail 逐案](phase-a/fail-cases.json)",
        "- 阶段 A 初审 175 次 Verifier 拒绝事件，确认 48 次误判，涉及 19 案。"
        "其中 8 次涉及未来建议或条件表达，40 次涉及来源指令归属。"
        "事件可以同时含合理拒绝理由。"
        "[拒绝事件审计](phase-a/verifier-events.json) · [根因报告](phase-a/根因报告.md) · [逐字节复现证据](phase-a/reproduction-integrity.json)",
        "", "## 阶段 B / C · 确定性修复与静态门禁", "",
        "- 28 个精确等价回放复用原响应与消费次数。"
        "23 个只涉及同一单行源码的已观测范围，5 个涉及同一业务实体的查询措辞。"
        "分区路径须先取得索引，外域、错误键和耗尽回放仍被拒绝。"
        "[精确回放清单](exact-replay.json)",
        "- Verifier 把明确归属的外部引文及建议列表中的祈使表达和本次实际执行区分开来。"
        "实际执行仍需绑定 Tool Events、调用 ID、执行状态和证据，失败披露继续验证。"
        "冻结前的 191 项回归通过，另有 1 项双层时限测试和 1 项中断恢复测试通过。"
        "[首次 RED](red.log) · [安全边界 RED](review-red.log) · [补充 RED](attribution-red.log) · [冻结配置 GREEN](frozen-green.log)",
        "- 请求时限由 20 秒调整为 25 秒，覆盖历史 22.242 秒最大值并保留约 2.8 秒余量。"
        "案例总时限由 60 秒调整为 75 秒，为单轮增加的 5 秒和多轮累积留出空间。"
        "Runtime 维持原轮次和重复调用限制。同步 HTTP 仍使用套接字超时与 Runtime 的截止时间检查，"
        "持续缓慢传输时两者的语义有所不同。"
        "[双层时限测试](timeout-test-green.log)",
        "- 静态门禁在在线凭证加载前验证冻结哈希、路径边界、参数 Schema、原设计路由、证据 ID、"
        "RBAC、权限拒绝和消费次数。模型 API 调用 0。"
        "[预检代码](preflight.py) · [反例测试](test_preflight.py)",
    ])
    if baseline_review:
        report.insert(report.index("## 阶段 B / C · 确定性修复与静态门禁") - 1,
                      f"- 新旧逐事件交叉复核另外确认 {len(baseline_review['supplemental_rows'])} 次基线误判，"
                      "包括一个获授权后才执行的建议和四次工具名元数据误识别。"
                      f"最终基线误判 / 合理拒绝 / 未能确定为 {baseline_review['confirmed_false_positive']} / "
                      f"{baseline_review['justified_rejection']} / {baseline_review['unresolved']}。"
                      "补充标签独立归档，初审产物保留原摘要。"
                      "[补充复核](baseline-verifier-supplement.json)")
    if (HERE / "static-preflight.json").exists():
        s = read(HERE / "static-preflight.json")
        report.append(f"- 声明路径覆盖 {s['covered_paths']}/{s['required_paths']}，包括 {s['authored_routes']} 条原设计路线、"
                      f"{s['fixture_steps']} 个回放步骤、{s['permission_steps']} 个审批停点和 {s['blocked_steps']} 个受阻步骤。"
                      "[静态验收结果](static-preflight.json)")
    if (HERE / "verifier-replay.json").exists():
        r = read(HERE / "verifier-replay.json")
        report.append(f"- 同答复离线重放移除了 {r['all_false_tools_removed']}/{r['total_reviewed']} 次事件中的全部已确认误判工具。"
                      f"8 次未来态误判的残留为 {r['future_residual_events']}。"
                      f"来源归属残留 {r['residual_events']} 次，逐事件可查。"
                      "[同答复重放](verifier-replay.json)")
    report.extend(["", "## 阶段 D · 在线预检与复测", ""])
    for name, m in metrics["preflights"].items():
        s = read(HERE / name / "summary.json")
        report.append(f"- 在线预检实测 {m['observed'].get('outcome_rows', 0)}/{m['planned']}，"
                      f"Pass / Fail / Invalid 为 {m['Pass']} / {m['Fail']} / {m['Invalid']}，"
                      f"状态 `{s['status']}`。累计护栏 ¥{s['budget_guard_cumulative_cny']:.6f}。"
                      f"[预检摘要]({name}/summary.json)")
        if s["status"] == "passed":
            c = s["coverage"]
            report.append(f"- 预检观察到 {c['exact_replay']} 次新回放、{c['approval_wait']} 次未执行审批停点、"
                          f"{c['blocked']} 次受阻及 {c['logical_fixture_timeout']} 次合成工具超时。"
                          "两份历史用例在新轨迹中的拒绝原因分别为既往调用未绑定、声明文本未逐字匹配。"
                          f"[预检 Verifier 事件]({name}-verifier-events.json)")
    if full:
        s = read(HERE / "dev-run-001-bailian/summary.json")
        interrupted = s.get("interrupted_cases", [])
        report.extend([
            f"- 全量实测 {full['observed'].get('outcome_rows', 0)}/160，"
            f"完整固定模型响应、轨迹和评分 {full['observed'].get('real_response_and_trace_and_grade', 0)}/160。"
            f"运行状态 `{s['status']}`。"
            "[全量登记](dev-run-001-bailian/registration.json) · [全量摘要](dev-run-001-bailian/summary.json)",
            f"- 工具尝试、执行、命中从 349 / 344 / 251 变为 {full['tools']['attempted']} / "
            f"{full['tools']['executed']} / {full['tools']['matched']}。原始失配原因分布为 `{json_inline(misses)}`。",
            f"- 新增精确回放在全量轨迹中命中 {full['scale06_exact_replays']['hits']} 次。"
            f"HTTP 请求 P50 / P95 / P99 分别为 "
            f"{'/'.join(number(full['http_latency_ms'][k] / 1000, '.3f', 's') for k in ('p50', 'p95', 'p99'))}。"
            f"提供方返回的结束原因分布为 `{json_inline(full['http_finish_reasons'])}`。",
            f"- HTTP 从 835 次变为 {full['http']['attempts']} 次。新版输入 / 输出 / 合计 token 为 "
            f"{full['tokens']['input']:,} / {full['tokens']['output']:,} / {full['tokens']['total']:,}。"
            "Scale-05 合计 2,595,867 token，估算 ¥6.911100。"
            f"已知用量全量估算 ¥{full['estimate_peak_cny_from_known_usage']:.6f}，"
            f"含预检的累计保守护栏 ¥{s['budget_guard_cumulative_cny']:.6f}，上限 ¥30。"
            "估算按北京忙时输入 ¥2、输出 ¥8 每百万 token，实际账单另行结算。"
            "[原始统计重算](metrics.json) · [百炼官方价格](https://help.aliyun.com/zh/model-studio/model-pricing)",
            f"- 新版 Invalid 原因为 `{json_inline(full['invalid_reasons'])}`。"
            "三次传输超时均无 HTTP 状态，一次 34.065 秒 HTTP 200 晚于逻辑时限。"
            "历史七条 Invalid 本轮均形成有效评分，其中两条 Pass、五条 Fail。"
            "[Invalid 交换和评分索引](metrics.json)",
        ])
        if interrupted:
            report.append(f"- 原进程中断时，{', '.join(interrupted)} 已发起请求并留下 HTTP 记录，"
                          "Runtime 终态和 Scorer 评分未落盘。该案按技术 Invalid 归档。"
                          "续跑在同一执行锁下从首个未发起案例开始。"
                          "工具数和案例延迟按可恢复轨迹计算，HTTP 与用量包含已归档的中断案交换。"
                          "预算额外预留一次可能未落盘的请求。"
                          "[恢复登记](dev-run-001-bailian/recovery-01.json) · [部分轨迹](interrupted-case-evidence.json) · [恢复测试](resume-test.log)")
    else:
        report.append("- 全量 Development 未执行。逐案对照明确标记未测项。")
    report.extend([
        f"- 新增 Pass {len(change['new_pass'])} 条，原 Pass 退化 {len(change['degraded'])} 条，"
        f"Invalid 状态变化 {len(change['invalid_status_changed'])} 条。"
        "[逐案对照](case-deltas.json) · [状态迁移和 case_id](transitions.json)",
        "", "## 复现与量化指标候选", "",
        "- 在仓库根目录执行 `python reports/p2-scale-06/preflight.py` 重做零 API 预检。"
        "阶段 A 可用 `attribute.py --output <新目录>` 重新生成。"
        "已归档的逐案评分、Runtime 事件和 HTTP 交换由 `collect_results.py results` 独立聚合。"
        "脚本采用独占写入，复算可在输出副本中执行。"
        "[完整性清单](SHA256SUMS) · [历史完整性证据](historical-integrity.json) · [执行锁核对](run-integrity.json)",
        "- 简历候选可写为「构建覆盖 160 条 Agent 开发案例的静态评测门禁，"
        "校验 443 条声明路径，定位 93 次工具回放失配并修复其中 28 个精确参数等价项，"
        "以 SHA-256 固化输入、提示词、实现和逐案结果。」",
    ])
    if verdict:
        report.insert(report.index("## 复现与量化指标候选") - 1,
                      f"- 新版 {verdict['total_rejection_events']} 次拒绝事件中，"
                      f"已确认误判 {verdict['confirmed_false_positive']} 次，"
                      f"合理拒绝 {verdict['justified_rejection']} 次，"
                      f"未能确定 {verdict['unresolved']} 次。"
                      f"误判中 {verdict['future_false_events']} 次涉及新出现的未来态写法，"
                      f"{verdict['attribution_false_events']} 次涉及来源归属，"
                      f"{verdict['metadata_false_events']} 次涉及元数据。"
                      "新发现保留在本轮冻结协议的原始判分中。"
                      "[新版逐事件归因](online-verifier-review.json)")
    if full and full["observed"].get("outcome_rows", 0) == 160:
        report.append(f"- 在线指标可写为「同一百炼模型复测 160 条 Development，"
                      f"自动合同通过 {full['Pass']}/{full['contract_pass_denominator']}，"
                      f"估算模型费用 ¥{full['estimate_peak_cny_from_known_usage']:.2f}。」"
                      "数字限于冻结的合成 Development、单次运行和本轮协议。独立 Holdout 与人工 Gold 的结果仍无新增观测。")
    return "\n".join(report) + "\n"


def json_inline(value):
    import json
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


if __name__ == "__main__":
    with (HERE / "最终报告.md").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(build())

