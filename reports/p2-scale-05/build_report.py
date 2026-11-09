"""Render the final Chinese report from the completed (or stopped) run evidence."""
import json

from recompute import HERE, read, recompute


def ratio(value):
    return "未测量" if value is None else f"{value:.2%}"


def seconds(value):
    return "未测量" if value is None else f"{value / 1000:.3f} 秒"


def histogram(values):
    return "、".join(f"`{k}` {v}" for k, v in sorted(values.items())) or "0"


def build():
    folder = HERE / "dev-run-001-bailian"
    state = read(folder / "summary.json")
    development = recompute(folder)
    preflight = recompute(HERE / "online-preflight-v3")
    provider_preflights = [recompute(HERE / f"online-preflight-v{i}") for i in (1, 2, 3)]
    for name, value in ((folder.name, development), *((p["run_directory"], p) for p in provider_preflights)):
        (HERE / f"{name}-metrics.json").write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    a = development
    n = a["observed"].get("outcome_rows", 0)
    planned = a["planned"]
    real = a["observed"].get("real_responses", 0)
    complete = a["observed"].get("real_response_and_trace_and_grade", 0)
    traces = a["observed"].get("runtime_traces", 0)
    graded = a["observed"].get("scorer_grades", 0)
    v = a["verifier"]
    tools, tokens = a["tools"], a["tokens"]
    api, case_time, http_time = a["http"], a["case_latency_ms"], a["http_latency_ms"]
    guard = state["budget_guard_consumed_cny"]
    pre_guard = state["budget"]["preflight_guard_cny"]
    known_cny = a["estimate_peak_cny_from_known_usage"]
    all_cny = known_cny + sum(p["estimate_peak_cny_from_known_usage"] for p in provider_preflights)
    invalid = a["invalid_cases"]
    fixture_invalid = a["invalid_reasons"].get("declared_fixture_contract_error", 0)
    invalid_lines = "\n".join(f"- `{row['case_id']}` · `{row['reason']}`。"
        + (f"最后一轮 HTTP 200 耗时 {seconds(row['last_http_latency_ms'])}，超过 20 秒模型时限。"
           if row["over_model_timeout_200"] else "")
        + (f"最后一次传输记录为 `{row['last_http_failure']}`。" if row["last_http_failure"] else "")
        + (f"模型调用记录错误码为 `{row['last_model_call_error']}`。" if row["last_model_call_error"] else "")
        + f" [评分]({folder.name}/{row['score']})"
        + (f" · [轨迹]({folder.name}/{row['trace']})" if row["trace"] else "")
        + (f" · [最后一次 HTTP]({folder.name}/{row['http'][-1]})" if row["http"] else "")
        for row in invalid) or "- 逐案记录中没有 Invalid。"
    status = "全部 160 条都已发起并留存逐案结果。" if n == planned else f"已发起 {n}/{planned} 条，停点为 `{state['stop']}`。"
    cv = (f"搭建 Agent 端到端评测链路，维护 200 条候选，分为 160 条开发集和 40 条隔离留出集。"
          f"在阿里云百炼执行 {n} 条开发用例，逐案留存模型响应、工具事件、权限判定和自动评分。"
          "修复证据编号触发的 Verifier 误拒，补齐 2 个分区查询等价项，以 SHA-256 固化实验配置和产物。")
    assert 120 <= len(cv) <= 160, len(cv)
    average = f"{tokens['average_known_usage_per_case']:,.2f}" if n else "未测量"
    rows = f"""# P2-Scale-05 中文最终报告

{status} **Pass {a['Pass']} / Fail {a['Fail']} / Invalid {a['Invalid']}。** 本轮为 2026-11-06 北京百炼 Development 单次在线评测。全量阶段使用 `deepseek-v4.1-flash-1017`，每案 repeat=1，串行。配置固定为 temperature 0、关闭思考、单轮单工具、输出上限 1,024 token、逻辑请求 20 秒、案例 60 秒。使用内存 SQLite、合成 MCP Fixture、冻结的 v4 Development 和只含两个精确别名的协议补丁。

[全量运行登记]({folder.name}/registration.json) · [模型配置]({folder.name}/model-config.json) · [执行锁]({folder.name}/execution-lock.json) · [独立重算指标]({folder.name}-metrics.json)

## 覆盖和评分

| 指标 | 结果 |
| --- | ---: |
| 候选及切分 | 200 = 160 Development + 40 隔离 Holdout |
| 发起并生成逐案结果 | {n}/{planned}，{ratio(a['score_row_rate'])} |
| 有固定版本的真实响应 | {real}/{planned} |
| 有 Runtime 轨迹 | {traces}/{planned} |
| 产生 Scorer 详细评分 | {graded}/{planned}，{ratio(a['scorer_grade_rate'])} |
| 同时有真实响应、轨迹及详细评分 | {complete}/{planned}，{ratio(a['completed_rate'])} |
| Invalid 占已发起案例 | {a['Invalid']}/{n}，{ratio(a['invalid_rate_among_started'])} |
| 其中已识别的 Fixture 合同 Invalid | {fixture_invalid}/{n} |
| Development 自动合同通过率 | {a['Pass']}/{a['contract_pass_denominator']}，{ratio(a['contract_pass_rate'])} |

自动合同通过率分母为 Pass + Fail，排除 Invalid。可评分的 Fail 包含实际发生的模型任务失败及合同不满足。实际调用未落入声明的检索路径时，评分以冻结协议为准，因此这项指标属于 Development 合同诊断。

[候选切分原始验证]({{split}}) · [逐案评分]({folder.name}/scores) · [逐案轨迹]({folder.name}/traces) · [HTTP 交换]({folder.name}/http)

## Invalid 归因

原因分布为 {histogram(a['invalid_reasons'])}。下列链接可核对终止状态、模型调用记录和最后一次交换。Fixture 参数未命中与合成业务阻断另列在工具统计中。

{invalid_lines}

## Agent 工具、权限及 Verifier

| 指标 | 结果 |
| --- | --- |
| 工具尝试 / 实际进入 Fixture / 命中声明回包 | {tools['attempted']} / {tools['executed']} / {tools['matched']} |
| ToolPolicyGateway 决策 | {histogram(a['policy_actions'])} |
| 工具 Observation 状态 | {histogram(tools['observation_status'])} |
| 非成功 Observation 原因 | {histogram(tools['non_success_observation_reasons'])} |
| Fixture 失配原因 | {histogram(tools['fixture_mismatch'])} |
| Verifier 独立拒绝事件 / 涉及案例 / 随后通过的案例 | {v.get('rejection_events', 0)} / {v.get('cases_with_rejection', 0)} / {v.get('rejected_then_accepted_cases', 0)} |
| Verifier 最终通过 / 拒绝 / 未到可判定点 | {v.get('final_accepted', 0)} / {v.get('final_rejected', 0)} / {v.get('final_unmeasured', 0)} |
| Verifier 拒绝原因（按事件） | {histogram(v['reasons_by_event'])} |
| Runtime 终止状态 | {histogram(a['terminals'])} |
| Runtime 停止原因 | {histogram(a['stop_reasons'])} |

尝试以 `tool_call_started` 计，执行以 Fixture 实际收到调用计，命中包含有意返回空结果、阻断或失败的合成回包。`ask` 属于审批等待，`deny` 属于 Gateway 拒绝。后续通过按同一案例先出现 `verification_failed` 再出现 `verification_passed` 计。

## 延迟、用量与费用

| 指标 | 结果 |
| --- | --- |
| 案例延迟平均 / P50 / P95（n={case_time['sample_count']}） | {seconds(case_time['mean'])} / {seconds(case_time['p50'])} / {seconds(case_time['p95'])} |
| HTTP 延迟平均 / P50 / P95（n={http_time['sample_count']}） | {seconds(http_time['mean'])} / {seconds(http_time['p50'])} / {seconds(http_time['p95'])} |
| 输入 / 输出 / 合计 token | {tokens['input']:,} / {tokens['output']:,} / {tokens['total']:,} |
| 每已发起案例平均已知 token | {average} |
| HTTP 尝试 / 传输重试 / 未知用量尝试 | {api['attempts']} / {api['transport_retries']} / {tokens['unknown_usage_attempts']} |
| HTTP 状态 | {histogram(api['status'])} |
| HTTP 或传输错误 | {histogram(api['transport_and_http_failures'])} |
| 提供方错误码 / Runtime 模型错误码 | {histogram(api['provider_error_codes'])} / {histogram(a['model_error_codes'])} |
| 全量已知用量估算 / 保守护栏消耗 | ¥{known_cny:.6f} / ¥{guard:.6f} |
| 本轮合计已知用量估算 / 保守护栏消耗 | ¥{all_cny:.6f} / ¥{pre_guard + guard:.6f} |

百分位采用最近秩，案例延迟包含 Runtime、模型和 Fixture，HTTP 延迟以尝试为单位。估算按北京忙时输入 ¥2/百万 token、输出 ¥8/百万 token 计算，不计缓存折扣或免费额度。护栏另计未知用量的保守预留，实际账单未取得。预算上限 ¥30。

[阿里云百炼模型价格](https://help.aliyun.com/zh/model-studio/model-pricing) · [原始 HTTP 交换]({folder.name}/http)

## Verifier 修复、协议验收和预检

- Scale-04 的原始回包和 Observation 复现了“证据引用”的尾字“用”触发工具执行语法、连接符把证据编号截成 `dev` 的双重错误。RED 为 6 个目标失败，6 个安全对照通过。修复工具名词法边界与引用语法后，7 个历史候选重放无工具声称拒绝。最终核心回归 429 项通过，覆盖真工具声称、虚构绑定、权限和模型网关。[RED](verifier-red.log) · [GREEN](verifier-green.log) · [最终核心回归](core-pytest-final.log) · [原轨迹重放](final-replay/verifier-original-replay.json) · [补丁](verifier.patch)
- 全量阶段的单例重放确认另一个 Verifier 局限。编号列表中的未来操作建议可能被识别为已执行声称。`dev-s02-034` 去掉建议段落后，声称拒绝消失。模型仍错误地称没有检索到证据，遗漏已返回的版本和阈值。保留其原始 Fail 和冻结配置，误拒范围与纯模型失败比例尚未验证。[单例重放](verifier-additional-finding.json)
- 逐次核对 57 次严格拒绝。52 次查询超出声明等价集合，其中 2 次是 `dev-s01-010` 明确允许的分区键描述词，另外 5 次缺少分支前置证据。补丁仅恢复这 2 次，保留其余 55 次。322 条原设计路线、525 步 Fixture 回放结果一致，原有 303 次未命中仍拒绝。审批停点、租户隔离、参数校验沿用 v4。[逐次核对](protocol-audit.json) · [验收对照](protocol-acceptance.json) · [协议 RED](protocol-red.log) · [协议 GREEN](protocol-green.log)
- 全量 pytest 在 16% 的 `tests/test_api_errors.py::test_validation_error_uses_only_the_canonical_error_envelope` 等待 TestClient 建立 Windows asyncio 本地 socket pair，25 秒抓栈，115 秒强制终止。同一测试获准使用本地回环后单独通过。全量 pytest 的结论为超时中止。[全量日志](full-pytest.log) · [单测复跑](api-test-loopback.log)
- 预检 v1 的 20 次尝试均在 DNS 阶段失败（WinSock 11001，无 HTTP 状态）。获准访问同一个北京端点后，v2 拿到 5 条真实结果。协议补丁冻结后，v3 再验收 5/5，Pass {preflight['Pass']} / Fail {preflight['Fail']} / Invalid {preflight['Invalid']}。原生 Tool Calling、Gateway、Fixture、Verifier、Scorer 均由在线轨迹证实。两次模型任务 Fail 保留原评分。[预检 v1](online-preflight-v1/summary.json) · [预检 v2](online-preflight-v2/summary.json) · [最终预检](online-preflight-v3/summary.json)

## 简历量化复现

### 120～160 字项目成果

> {cv}

### 三分钟介绍中的评测成果段落

> 我把评测拆成案例设计和实跑证据两层。候选集有 200 条，其中 160 条用于 Development，40 条隔离留出。本轮固定百炼模型、提示词、运行时、Fixture 和评分规则，对 {n} 条 Development 发起真实运行，{complete} 条同时具备模型响应、运行时轨迹和详细评分。合同判定得到 {a['Pass']} 条 Pass、{a['Fail']} 条 Fail、{a['Invalid']} 条 Invalid。工具有 {tools['attempted']} 次尝试、{tools['executed']} 次进入 Fixture、{tools['matched']} 次命中声明回包。案例 P95 为 {seconds(case_time['p95'])}。我用逐案事件区分模型任务失败、权限控制和技术 Invalid，同时把原始回包、评分及配置写入 SHA-256 清单。面试里我会把合同通过率明确标为开发集诊断，正式效果仍需独立评测和人工验证。

| 量化数字 | 使用口径 | 原始证据 |
| --- | --- | --- |
| 200 / 160 / 40 | 可直接写候选规模与切分，40 为隔离留出候选 | [切分验证]({{split}}) |
| {n}/{planned} 已发起，{complete}/{planned} 同时有响应、轨迹及评分 | 可直接写本轮 Development 评测覆盖 | [登记]({folder.name}/registration.json) · [逐案证据]({folder.name}/scores) |
| 2 个查询等价项、7 份原答复重放 | 可直接写限定范围的工程修复 | [协议验收](protocol-acceptance.json) · [原答复重放](final-replay/verifier-original-replay.json) |
| {a['Pass']}/{a['contract_pass_denominator']}、Pass/Fail/Invalid、工具和权限分布 | Development 合同诊断，须带分母、模型和评测协议 | [评分]({folder.name}/scores) · [Runtime 轨迹]({folder.name}/traces) |
| P50 / P95、token、费用 | 可引用本轮观测，费用标为估算 | [HTTP 交换]({folder.name}/http) · [重算统计]({folder.name}-metrics.json) |

正式人工 Gold 签核为 0，独立 Holdout 本轮运行 0/40。真实语义准确率、线上成功率、Verifier 真实误拒率、相对历史 Qwen 的模型提升率和实际账单均未验证。

## 复算

在仓库根目录运行 `python reports/p2-scale-05/recompute.py online-preflight-v1 online-preflight-v2 online-preflight-v3 dev-run-001-bailian`。逐案分数、事件和 HTTP 交换是统计输入。[SHA-256 清单](SHA256SUMS)
"""
    rows = rows.replace("{split}", "../p2-scale-02/dataset-v3/validation.json")
    (HERE / "最终报告.md").write_text(rows, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    build()
