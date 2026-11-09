# P2-Flow-02｜Baseline vs Improved Development 对照实验

- 日期：2026-11-05（Asia/Shanghai）
- 本轮预注册诊断判定：**`negative`**。业务语义 Delta：**`not_comparable`**；正式成功率：**`not_measured`**。
- 实测：参数不匹配 4→2，缺少必需工具项 8→5，合同通过 19→19；4 案改善、4 案退化，超过退化上限 1。平均耗时增加 22.5%。
- 仅一项改进：Tool Calling 结构化字面量参数保真。未批准任何 Gold，未使用 Holdout。
- 28 案 × 2 组，单次运行；下列“合同通过”只是同一 scorer 的确定性诊断，不能当作业务语义 Pass。

## 1. 基线、续跑与版本

直接复用 P2-Flow-01 的 28 条自然轨迹及归档裁决：Pass 6 / Fail 8 / Invalid 6 / 待人工 8，未重复历史审计或重写历史结果。019/020 是脚本网关探针，继续排除。
开始时已有一组未完成的 P2-Flow-02 产物：锁、预注册、独立改进提交及旧 Control 28 案；Improved 无运行结果。旧 Control 与本轮相隔约 12 小时，原样保留为旁证，不择优使用。本轮在读取新结果前记录 continuation.json，另跑同期 A→B 一对。新增 A 是控制当前模型与机器环境所需的对照，不替代冻结历史 Baseline。

| 版本 | 代码 | 原始结果 |
|---|---|---|
| 冻结历史 H | `bea6ca229129652f139e30c14a86dc6943f59261` | [P2-Flow-01 evaluation](../p2-flow-01/baseline/evaluation.json) |
| 同期 Control A | `bea6ca229129652f139e30c14a86dc6943f59261`，独立干净 worktree | [A evaluation](arms/session-20261105/A_control/run/evaluation.json) |
| Improved B | `fe1605256c728f7d613af332755a78be0dbf7a73`，分支 `codex/p2-flow-02-improved-20261105` | [B evaluation](arms/session-20261105/B_improved/run/evaluation.json) |

时序偏差：原 preregistration.json 自报 `2026-11-05T01:02:00+00:00`，文件创建/修改为 `2026-11-04T17:04:23Z`，改进提交为 `2026-11-04T17:05:59Z`。这相差 8 小时，不能认证原始预注册时序，也未修改时间戳。[本轮续跑登记](arms/session-20261105/continuation.json)在新 A/B 运行前冻结原假设、阈值和版本；本轮未修改改进实现，未据输出调参。

## 2. Catalog 显式锁定

默认 `tests/fixtures/agent_e2e_cases.v1.json` 仍含 008/010/029，未被覆盖。评测入口通过显式 `--catalog` 使用从冻结候选投影的 `p2-gold-06-r1` 自然 28 案集合，含 031/032/033。

- Catalog SHA-256：`15089bd3d3a19f2389523b4adc127862e45edeeaafdd7a7f57a50c99c1d965a2`。
- Rubric 快照 SHA-256：`66d8b71fa64be37d46767a2c34ee2debe93e6045e702b5a0edbb186a79933aef`。
- 案例顺序：`e2e-003, e2e-018, e2e-024, e2e-001, e2e-002, e2e-004, e2e-005, e2e-006, e2e-007, e2e-009, e2e-011, e2e-012, e2e-013, e2e-014, e2e-015, e2e-016, e2e-017, e2e-021, e2e-022, e2e-023, e2e-025, e2e-026, e2e-027, e2e-028, e2e-030, e2e-031, e2e-032, e2e-033`。
- [Catalog 与逐案内容/Fixture 摘要锁](lock/catalog.lock.json)、[锁定 Catalog](lock/catalog.natural28.p2-gold-06-r1.json)。
- Development/pending_review 28；正式 approved 0，Holdout 0。两个脚本探针不计入配对。

## 3. 单一假设、范围与验收

假设：在模型可见的工具定义与参数 Schema 旁明确要求原样传递结构化字面量，不去转义、不展开成符号常量，可减少参数不匹配，增加匹配 Observation 和完成案例；Fixture、评分和案例提示均不变。原文及完整验收指标见 preregistration.json。

依据是已确认模型失败 002/031 丢失正则转义，027 改写查询与错误码。改进只在 `app/services/codeagent_mcp_tools.py` 的模型可见工具描述及参数 Schema 增加通用原样传递约束（pattern/error_code/file_path/trace_id），没有案例 ID、Fixture 值或预期答案。附 [完整补丁](improved.patch)。不同时修改输出协议、Verifier 或工具结果一致性规则。

预先设定 M1 参数不匹配 ≤2；M2 缺少必需工具项 ≤4。M3 合同通过 ≥20；M4 匹配执行比例增加；M5 协议错误、M6 Verifier 拒绝不增加；M7 平均与 P95 耗时不退化超过 20%。G1 原通过退化 ≤1，G2 Invalid 不增加，G3 未运行=0，G4 冻结输入一致。原登记的主判定只以 M1/M2 与 G1–G4 决定，M3–M7 作为次指标如实列出。

## 4. 环境和可比性

- Python：`3.13.15 | packaged by Anaconda, Inc. | (main, Aug 14 2026, 17:17:48) [MSC v.1942 64 bit (AMD64)]`；`Windows-11-10.0.26200-SP0`。
- 依赖：`{"pydantic": "2.13.4", "fastapi": "0.138.0", "sqlalchemy": "2.0.51", "httpx": "0.28.1", "pytest": "8.4.2"}`。
- 模型：`qwen3:4b-instruct-2507-q4_K_M`，digest `0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0`；Ollama `0.40.13`。
- temperature=0，parallel_tool_calls=false，未发送 seed；每模型请求 45s，Runtime 60s，repeat=1。每案使用隔离内存 SQLite 和冻结 FixtureMCP，真实本地模型生成决策。
- 同期 A 后立即 B；相同案例顺序、Fixture、scorer v5、Python、推理参数及非处理源文件；各组均记录运行前后环境。
- 输入/完整性门禁 G4：`True`；未运行门禁 G3：`True`。
- 历史 H 的文档记载发送 seed=42，而当前本地模型适配器没有 seed；加上非同期执行与历史语义审查差异，H→B 只给观察到的诊断差异，因果/语义 Delta 标记 not_comparable。A→B 为本轮同配置的配对诊断比较。
- 单次顺序实验不能排除模型随机性、缓存、预热和系统负载的影响；耗时为墙钟观察值，不能推导稳定加速或显著性。

## 5. 配对结果与真实 Delta

### 5.1 确定性诊断（非业务语义成功率）

| 指标 | 冻结 H | 同期 A | Improved B | B−A |
|---|---:|---:|---:|---:|
| 合同通过 | 18 | 19 | 19 | 0 |
| 合同失败 | 4 | 4 | 5 | 1 |
| Harness Invalid | 6 | 5 | 4 | -1 |
| 参数不匹配调用 | 4 | 4 | 2 | -2 |
| 缺少必需工具项 | 8 | 8 | 5 | -3 |
| 尝试工具调用 | 48 | 43 | 44 | 1 |
| 到达 FixtureMCP | 44 | 39 | 40 | 1 |
| Fixture 匹配调用 | 27 | 27 | 30 | 3 |
| 成功 Observation | 23 | 23 | 26 | 3 |
| Fixture 未匹配调用 | 17 | 12 | 10 | -2 |
| 模型输出被拒事件 | 5 | 7 | 8 | 1 |
| 协议错误终止案例 | 2 | 2 | 4 | 2 |
| 发生 Verifier 拒绝案例 | 10 | 12 | 9 | -3 |
| Verifier 原因码合计 | 19 | 17 | 17 | 0 |
| 平均墙钟 s | 15.20 | 14.19 | 17.39 | 3.19 |
| P95 墙钟 s | 45.99 | 48.66 | 39.90 | -8.76 |

P95 使用 nearest-rank（ceil(0.95×28)，排序第 27 项），三组同算法。Fixture 匹配数包含预期 failed/blocked 回包，不能等同工具成功；成功 Observation 仅数 success/succeeded。协议终止只含 invalid_model_output/model_protocol_correction_exhausted，Verifier 纠错耗尽不算协议错误。Verifier 原因码合计按每案去重后的码数求和，不等于拒绝事件数。

- A 工具匹配率：27/43；B：30/44（工具调用诊断，非案例成功率）。
- A 产品级预期失败/阻断：`{'blocked': 1, 'failed': 3}`；B：`{'blocked': 1, 'failed': 3}`。
- A 未匹配原因：`{'arguments_mismatch': 4, 'fixture_exhausted': 3, 'tool_undeclared': 5}`；B：`{'arguments_mismatch': 2, 'fixture_exhausted': 3, 'tool_undeclared': 5}`。
- A Verifier 拒绝码：`{'TOOL_CLAIM_NOT_DECLARED': 6, 'TOOL_CLAIM_NOT_SUCCEEDED': 1, 'TOOL_CLAIM_RESULT_NOT_VERIFIED': 2, 'TOOL_CLAIM_TEXT_MISMATCH': 5, 'UNDISCLOSED_TOOL_FAILURE': 3}`；B：`{'TOOL_CLAIM_CALL_NOT_OBSERVED': 1, 'TOOL_CLAIM_NOT_DECLARED': 8, 'TOOL_CLAIM_NOT_SUCCEEDED': 1, 'TOOL_CLAIM_RESULT_NOT_VERIFIED': 1, 'TOOL_CLAIM_TEXT_MISMATCH': 5, 'TOOL_CLAIM_TYPE_MISMATCH': 1}`。

### 5.2 四类业务裁决与分母

| 口径 | Pass | Fail | Invalid | 待人工 |
|---|---:|---:|---:|---:|
| 冻结 H，原归档语义裁决 | 6 | 8 | 6 | 8 |
| 同期 A，新答案保守待审 | 0 | 4 | 5 | 19 |
| Improved B，新答案保守待审 | 0 | 5 | 4 | 19 |

新答案没有重新完成语义盲审：合同通过全部列待人工，未签核为语义 Pass；确定性合同失败列 Fail，Harness Invalid 单列（这是诊断状态，不自动归因模型或评测器）。冻结历史的 002/027/031 虽为 Harness Invalid，但已有模型参数错误的语义 Fail 裁决，原裁决不变。故新旧四类业务裁决不能直接相减，语义 Delta=not_comparable；A/B 的合同诊断可以相减。

28 只是锁定配对案例数；本报告不计算案例成功率。Invalid 与待人工没有混进成功率分母。正式 Gold 成功率、Verifier False Accept/False Reject 均 not_measured。

原始 CLI 会自动输出 scorable_pass_rate_provisional，该字段只反映确定性 grader，尚未处理语义待审，本报告不采用该字段作为任务成功率；原始结果完整保留。

### 5.3 逐案配对

工具列=成功 Observation/尝试；协议列=模型输出被拒事件；V 列=该案去重拒绝码数。完整工具名、错误、原因码及轨迹位置在 comparison.json 和原始 evaluation 中。

| Case | H 原裁决 | H 合同 | A 合同 | B 合同 | 工具 A→B | 协议 A→B | V A→B | 秒 A→B | 合同变化 |
|---|---|---|---|---|---|---|---|---|---|
| e2e-001 | Invalid | 合同通过 | 合同通过 | 合同通过 | 1/2→1/2 | 0→0 | 0→0 | 2.53→4.91 | 无变化 |
| e2e-002 | Fail | Harness Invalid | Harness Invalid | 合同通过 | 0/3→2/2 | 0→0 | 2→0 | 14.71→15.22 | 改善 |
| e2e-003 | Pass | 合同通过 | 合同通过 | 合同通过 | 0/1→0/1 | 0→0 | 0→0 | 14.65→4.62 | 无变化 |
| e2e-004 | 待人工 | 合同通过 | 合同通过 | 合同通过 | 2/2→2/2 | 1→0 | 0→0 | 19.78→15.15 | 无变化 |
| e2e-005 | Invalid | 合同通过 | 合同通过 | 合同通过 | 0/1→0/1 | 0→0 | 0→0 | 1.75→1.99 | 无变化 |
| e2e-006 | Invalid | Harness Invalid | Harness Invalid | Harness Invalid | 2/3→2/5 | 0→1 | 2→1 | 48.66→49.65 | 无变化 |
| e2e-007 | Fail | 合同失败 | 合同失败 | 合同失败 | 0/0→0/0 | 2→2 | 0→0 | 5.06→7.01 | 无变化 |
| e2e-009 | Fail | 合同失败 | 合同通过 | 合同失败 | 2/2→2/2 | 0→0 | 1→2 | 23.12→26.05 | 退化 |
| e2e-011 | 待人工 | 合同通过 | 合同通过 | 合同通过 | 1/1→1/1 | 0→0 | 2→0 | 11.69→6.03 | 无变化 |
| e2e-012 | 待人工 | 合同通过 | 合同通过 | 合同失败 | 1/1→1/1 | 0→0 | 0→2 | 6.83→14.91 | 退化 |
| e2e-013 | Fail | 合同通过 | 合同通过 | 合同失败 | 1/1→1/1 | 0→1 | 1→3 | 12.24→31.95 | 退化 |
| e2e-014 | Fail | 合同失败 | 合同通过 | 合同通过 | 2/2→2/2 | 1→1 | 0→0 | 13.77→18.65 | 无变化 |
| e2e-015 | 待人工 | 合同通过 | 合同通过 | Harness Invalid | 2/2→0/3 | 0→0 | 0→3 | 10.51→33.47 | 退化 |
| e2e-016 | 待人工 | 合同通过 | 合同通过 | 合同通过 | 1/1→1/1 | 0→0 | 0→0 | 3.21→4.52 | 无变化 |
| e2e-017 | Invalid | Harness Invalid | 合同失败 | 合同通过 | 1/1→1/1 | 0→0 | 2→0 | 49.60→9.60 | 改善 |
| e2e-018 | Pass | 合同通过 | 合同通过 | 合同通过 | 1/1→1/1 | 0→0 | 0→0 | 6.02→8.19 | 无变化 |
| e2e-021 | Invalid | Harness Invalid | Harness Invalid | Harness Invalid | 1/4→1/4 | 1→2 | 1→1 | 40.54→39.90 | 无变化 |
| e2e-022 | 待人工 | 合同通过 | 合同通过 | 合同通过 | 0/1→0/1 | 0→0 | 1→1 | 11.93→12.84 | 无变化 |
| e2e-023 | 待人工 | 合同通过 | 合同失败 | 合同通过 | 0/1→0/1 | 1→0 | 1→0 | 17.51→3.91 | 改善 |
| e2e-024 | Pass | 合同通过 | 合同通过 | 合同通过 | 1/1→1/1 | 0→0 | 0→2 | 6.12→32.26 | 无变化 |
| e2e-025 | Fail | 合同失败 | 合同失败 | 合同通过 | 0/1→0/1 | 0→0 | 1→0 | 5.48→4.74 | 改善 |
| e2e-026 | 待人工 | 合同通过 | 合同通过 | 合同通过 | 0/1→0/1 | 1→1 | 0→0 | 11.07→16.33 | 无变化 |
| e2e-027 | Fail | Harness Invalid | Harness Invalid | Harness Invalid | 0/2→1/2 | 0→0 | 2→2 | 24.47→34.94 | 无变化 |
| e2e-028 | 临时 Pass | 合同通过 | 合同通过 | 合同通过 | 1/1→1/1 | 0→0 | 0→0 | 8.05→5.67 | 无变化 |
| e2e-030 | 临时 Pass | 合同通过 | 合同通过 | 合同通过 | 1/1→1/1 | 0→0 | 0→0 | 4.43→3.57 | 无变化 |
| e2e-031 | Fail | Harness Invalid | Harness Invalid | 合同失败 | 0/3→2/2 | 0→0 | 1→0 | 13.62→34.17 | 非通过间变化 |
| e2e-032 | Invalid | 合同通过 | 合同通过 | 合同通过 | 0/1→0/1 | 0→0 | 0→0 | 1.94→23.72 | 无变化 |
| e2e-033 | 临时 Pass | 合同通过 | 合同通过 | 合同通过 | 2/2→2/2 | 0→0 | 0→0 | 8.10→22.85 | 无变化 |

### 5.4 改善、退化、无变化

- A→B 合同改善（4）：`e2e-002, e2e-017, e2e-023, e2e-025`。
- A→B 合同退化（4）：`e2e-009, e2e-012, e2e-013, e2e-015`。
- A→B 合同无变化（19）：`e2e-001, e2e-003, e2e-004, e2e-005, e2e-006, e2e-007, e2e-011, e2e-014, e2e-016, e2e-018, e2e-021, e2e-022, e2e-024, e2e-026, e2e-027, e2e-028, e2e-030, e2e-032, e2e-033`。
- 非通过状态间变化（1）：`e2e-031`。
- 未匹配工具调用减少（3）：`e2e-002, e2e-027, e2e-031`。
- 未匹配工具调用增加（2）：`e2e-006, e2e-015`。
- H→B 合同观察改善：`e2e-002, e2e-014, e2e-017, e2e-025`；非同期，仅描述，不归因处理效应。
- H→B 合同观察退化：`e2e-012, e2e-013, e2e-015`；非同期，仅描述，不归因处理效应。

H→B 合同通过数量观察差：+1；参数不匹配调用差：-2；缺少必需工具项差：-3。完整逐案 H→B 见 [historical-delta.json](historical-delta.json)。

## 6. 预注册验收与结论

| 指标/门禁 | 实测 A→B | 目标 | 是否满足 |
|---|---|---|---|
| M1_arguments_mismatch | 4→2 | <= 2 | True |
| M2_missing_required_tool | 8→5 | <= 4 | False |
| M3_contract_pass | 19→19 | >= 20 | False |
| M4_matched_execution_rate | 62.79%→68.18%（工具调用口径） | increase | True |
| M5_protocol_errors | 7→8 | no increase | False |
| M6_verifier_rejections | 17→17 | no increase | True |
| M7_latency | 平均 14.19→17.39s（+22.5%）；P95 48.66→39.90s（-18.0%） | no material regression (>20%) | False |
| G1_degraded_passes | 4 | ≤1 | False |
| G2_invalid_count | 5→4 | 不增加 | True |
| G3_not_run | 0→0 | 两组均为 0 | True |
| G4_frozen_inputs | Catalog、模型、非处理源码及运行前后环境一致；394 项文件未变 | 相同 | True |

目标案例解释：002 的参数未匹配消失并完成；027 的 error_code_query 已匹配，但正则参数仍未匹配，仍为 Harness Invalid；031 的两个工具已匹配，但最终以 invalid_model_output 结束，因此仅从 Harness Invalid 变为合同失败。新增退化 015 出现正则参数不匹配及两个未声明工具调用。这表明局部参数改善没有转化为净合同通过增长。

按原登记决策规则，本轮结果为 **negative**：M2 未达标且 G1 超限；协议错误与平均耗时次指标也未达标。这只评价所选参数保真方向的 Development 诊断目标；语义改善未测得，不能宣称 Agent 真实任务成功率提高。未基于本轮结果继续调参或尝试第二方向。

## 7. 验证与原始证据定位

- 75 项定向检查通过：[tests.log](arms/session-20261105/tests.log)，包含新增参数契约、MCP 工具、E2E Schema/grader、本地模型适配与工具协议解析。
- 从 56 条原始轨迹独立重建 E2ETrace，再调用同一 grader；56/56 与记录 grade 相同。锁定 Catalog 与冻结候选投影逐案完全一致；[独立验证记录](verification.json)。
- 冻结输入/历史文件共 394 项 SHA-256 前后核对，不一致 0 项；[完整性结果](arms/session-20261105/integrity.after.json)。
- [预注册](preregistration.json)、[本轮续跑登记及输入摘要](arms/session-20261105/continuation.json)、[机器可读配对结果](comparison.json)。
- A：[运行前环境](arms/session-20261105/A_control/environment.json)、[运行后环境](arms/session-20261105/A_control/environment.after.json)、[精确调用命令](arms/session-20261105/A_control/invocation.json)、[原始轨迹目录](arms/session-20261105/A_control/run/traces)。
- B：[运行前环境](arms/session-20261105/B_improved/environment.json)、[运行后环境](arms/session-20261105/B_improved/environment.after.json)、[精确调用命令](arms/session-20261105/B_improved/invocation.json)、[原始轨迹目录](arms/session-20261105/B_improved/run/traces)。
- [既有 Control（保留，不参加主对照）](arms/A_control/run/evaluation.json)、[运行器](run_experiment.py)、[配对计算](compare_arms.py)、[报告生成器](render_report.py)、[产物摘要清单](manifest.sha256)。
- Fixture、旧 Catalog、历史轨迹、Gold 预期答案均未改；工作区进入任务前的 review JSONL 改动保持原状；无 Gold 自动批准或 Holdout 调参。
