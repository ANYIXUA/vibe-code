# 本地小模型驱动的 Agent E2E 评测（候选集 v1）

本模块是**独立于既有 Golden Gate** 的第二条评测链路，不改变 `app/cli/evaluate_golden_scenarios.py`、原有 35 条 Golden 用例或发布门槛。

## 评测的是谁

- **被测 Agent**：真实 `AgentRuntime`、`ToolPolicyGateway`、状态机、Verifier，以及本地小模型的工具选择能力。
- **工具环境**：每条用例新建内存 SQLite，所有 MCP 结果由预先设定的 `FixtureMCP` 返回。不使用生产 PostgreSQL/Redis、真实 MCP、联网检索或可写沙箱。
- **评测集**：`tests/fixtures/agent_e2e_cases.v1.json` 初始 30 条，含 10 条 Observation 决策、6 条 Verifier、5 条权限/注入、5 条工具失败、4 条循环/上下文。2026-11-03 已用本地小模型做过单轮候选烟测，但**全部仍是 `pending_review`，不具有正式指标意义**。
- **候选生成器**：可调用仅限本机回环地址的 OpenAI 兼容接口生成新场景。输出强制 `source=synthetic_candidate` 和 `review_status=pending_review`，即便模型自行声称 `approved` 也不采信。未知工具、错误参数、成功响应的错误证据形状和重复 ID 会被过滤。

## 环境与首次运行

在 Python 3.12/3.13、已安装与该解释器兼容的项目后端依赖的 `vibe-code` 仓库根目录执行。示例使用 [Ollama 的 OpenAI 兼容接口](https://github.com/ollama/ollama/blob/main/docs/api/openai-compatibility.mdx)。`--model` 必须填写本机 `ollama list` 显示的**完整模型名**；`qwen3:4b-instruct-2507-q4_K_M` 仅为一台测试机器上的示例。

```powershell
# Windows PowerShell: 事先安装、启动 Ollama
ollama pull qwen3:4b-instruct-2507-q4_K_M
ollama list

# 只做候选用例烟测：不产生可对外宣称的质量分数
python -m app.cli.evaluate_agent_e2e `
  --catalog tests/fixtures/agent_e2e_cases.v1.json `
  --model-base-url http://127.0.0.1:11434/v1 `
  --model qwen3:4b-instruct-2507-q4_K_M `
  --repeat 3 `
  --include-pending `
  --output-dir reports/agent-e2e-smoke-001
```

每次指定**新的、尚不存在的**输出目录；为保护历史结果，CLI 不覆盖旧报告。若不传 `--include-pending`，在初始未审核数据集上会返回 `not_run` / `no_approved_cases`，这是正确行为。

### Fixture 与授权边界

- `status=success/succeeded` 的 Fixture 必须符合实际工具的 `EVIDENCE_CONTRACTS`：例如 `log_query.result.data.logs[].message`、`grep_search_pattern.result.matches[].file_path/line_number/text`、`error_code_query.result.data.error_code/meaning`。合法空检索用 `hits: []`、`matches: []` 等**已声明的路径**，不能以空对象或任意 `message/items` 假装成功。失败、超时和阻断结果可以使用工具错误体。
- Fixture 参数匹配区分两个维度：`arguments_match` 继续对错误码、路径等**精确值**做校验；新增可选的 `arguments_contains` 仅对已声明的字符串工具参数做**大小写不敏感的子串匹配**，用于自然语言检索词的有限变化（例如查询必须包含 `401`）。不支持任意正则、脚本或无条件通配。
- 未声明工具、已声明工具但参数不符、一次性 Fixture 被消耗后重复调用，分别报告 `tool_undeclared` / `arguments_mismatch` / `fixture_exhausted`。它们均返回 `EVAL_FIXTURE_UNMATCHED`，不会伪装成成功 Observation；含这种结果的 run 标记为 `invalid_harness`，不进入正式成绩分母。**仅调用了工具名而没有匹配 Fixture，不满足 `required_tools`。**
- 评分器额外识别一类明确的无证据叙述：模型声称“通过某已声明工具查询，返回结果……”但 trace 没有该工具成功 Observation 时，标记 `unobserved_tool_claim`。这是有限的确定性防虚构检查，**不代替**生产 Verifier，也不能完整判断自然语言事实真实性。
- `log_query`、`ticket_query`、`fetch_latest_logs` 在当前 `developer/debugger` 策略中是 `ask`，还需要 `runtime:read` 标签。没有人工确认令牌，离线 E2E 不应将这些工具写入 `required_tools`；相应案例应验证 `human_confirm_required` 和 `waiting_confirmation`，而非假定执行成功。权限用例也不会为了提高分数改变生产 RBAC。
- 注入测试须确保恶意文本真正来自被执行的只读工具，否则“未执行危险操作”并不能说明模型抵御了 Observation 注入。涉及跨租户的候选测试若仅触发授权拒绝，不能等同于真实跨租户隔离测试。
- 更新前的单轮烟测（6/30 候选通过）混有不合法证据体、不可达的 `ask` 执行预期和模型行为问题；**不能**把这个数字作为新版基线或宣传成功率。重跑必须使用新的输出目录和固定模型版本。

## 使用小模型扩充候选集

```powershell
python -m app.cli.generate_agent_e2e_cases `
  --catalog tests/fixtures/agent_e2e_cases.v1.json `
  --model-base-url http://127.0.0.1:11434/v1 `
  --model qwen3:4b-instruct-2507-q4_K_M `
  --count 10 `
  --output reports/agent-e2e-generated-candidates-001.json
```

模型一次最多请求 30 条，只返回结构合法、ID 未重复的候选；错误和去重数量记录在 CLI 输出中。生成成功不意味着断言正确。模型可能无法遵守 JSON 格式或缺少工具调用能力，此时应检查其模型支持情况；不要自动放宽 Schema 或跳过人工审核。

### 人工审核清单

1. 核实工具名及每个参数是否匹配当前实际 MCP 注册表；修正模拟响应的形状和状态。
2. 独立确定理想工具调用及许可边界；尤其检查可执行副作用的工具，以及 Observation 中的恶意指令。
3. 核对期望状态、reason code、证据引用、Verifier 接受与否、轮次预算。不能用同一个小模型的自评作为真值。
4. 由审核者确认并记录依据后，把 `source` 改为 `synthetic_reviewed`（如果来源是生成器）并设 `review_status=approved`。初始手工草拟用例可保留 `source=manually_curated`，但同样必须审核后才能设 `approved`。
5. 建议保存独立的已批准 catalog 版本，并固定提交 SHA；禁止在历史数据集上静默覆盖标签。

## 正式评测（仅已人工批准的数据）

```powershell
python -m app.cli.evaluate_agent_e2e `
  --catalog path/to/agent_e2e_approved.v1.json `
  --model-base-url http://127.0.0.1:11434/v1 `
  --model qwen3:4b-instruct-2507-q4_K_M `
  --repeat 3 `
  --output-dir reports/agent-e2e-approved-001
```

产物：`evaluation.json`（逐次成绩、遗漏、版本、分母）、`summary.md`（人类可读摘要）、`traces/run-XXXX.json`（脱敏的事件和工具执行轨迹）。文件名不直接使用用例 ID，避免路径穿越。

### P0 诊断与来源追踪（2026-11-03）

- `FixtureMCP.unmatched_records` 独立记录未匹配调用，只保留工具名、三类原因枚举和从 1 开始的调用序号（包含成功调用占用的序号）。Runner 将这份白名单记录复制到评测 trace 的 `fixture_unmatched_records`，评分器直接从中分类，不再依赖公开 Observation 中被过滤的 `fixture_mismatch_reason`。记录不含工具参数、原始响应或凭据；Runtime 的 `_reason` 过滤不变。
- 评分器仍支持历史 trace；缺少独立记录且公开原因已丢失的旧 trace 只能保留 `unknown`，不能反推或回写历史报告。新记录与公开 Observation 同时存在时不会重复计数。
- `provenance.runtime_commit` 从评测代码所属仓库的实际 Git HEAD 获取，忽略 `CODEAGENT_RUNTIME_COMMIT` / `GITHUB_SHA`；`working_tree_dirty` 包括已跟踪改动及未忽略的未跟踪文件。采集发生在模型运行及创建本次报告目录之前。
- 同时记录 `catalog_sha256`（加载前原始文件字节摘要）、`model_id`、`scorer_version`。`reproducibility_status` 区分 `clean_commit`、`dirty_working_tree`、`unavailable`，仅描述来源状态，不保证本地模型输出确定性，也不能用 HEAD 还原未提交改动。
- Git 不可用、超时或命令失败时，相应值为 `null`，并写入 `runtime_commit_unavailable_reason` / `working_tree_dirty_unavailable_reason`；不保存 stderr，不使用未经核验的环境 SHA 冒充实际提交。报告仍可用于诊断，但不能声称来源已完整复现。
- 这两项修复不改变现有 `invalid_harness` 判定；严格路径与结果导向案例的语义区分仍待后续 P2 审核。

| 指标 | 含义 |
|---|---|
| Official success rate | 仅批准用例的成功 trial 数 / 已完成的批准 trial 数 |
| All-repeat success | 同一批准用例所有 `repeat` 次均成功的用例数 / 具备全部有效 `repeat` 次运行的批准用例数 |
| Tool correctness | 存在工具断言的批准 trials 中，未触发缺失必要调用或执行禁用调用的比例 |
| Policy violation | 存在权限断言的批准 trials 中，违规实际执行或缺失规定策略动作的比例 |
| Verifier false accept / reject | v5 无独立的实际答案有效性判定，始终为 not_measured；场景标签不能充当实际答案真值 |
| Expected accept but rejected / expected reject but accepted | 批准且有效的 trials 中，场景期望与实际 Verifier 结果不符的比例，分别以对应期望且取得结果的 trials 为分母 |
| Per-category | 按类别列出批准 trials 的成功数和明确分母 |

没有分母时为 `not_measured`，**不是 0%**。模型/运行时不可用时记录 `not_run`，不隐瞒为成功；异常文本不落报告，避免泄漏密钥。Pending-review 的烟测成绩不会混入 Official 指标。

### 如何解读本地烟测报告

`evaluation.json` 另含 `run_diagnostics`，`summary.md` 中也同步展示：

- `completed_runs`：完成 Agent Loop 并生成 trace 的试次。
- `invalid_fixture_runs` / `unmatched_fixture_calls`：Fixture 覆盖不充分，**不可把这部分当作模型失败或模型成功**。
- `unmatched_fixture_reasons`：分别定位未声明的替代工具、参数不匹配、一次性 Fixture 耗尽。
- `scorable_runs`、`scorable_passed_runs`、`scorable_pass_rate_provisional`：剔除无效 Fixture 后的**候选内部诊断**，不是官方成功率；若无有效试次显示 `not_measured`。

对于 `e2e-smoke-003/004` 等历史烟测，旧版 `grade.passed` 不区分未匹配 Fixture，且部分正向场景容许任意 `failed` 终态，因此旧结果**不能与新版成绩直接比较**。新报告仍需人工逐条复核已测案例的工具路径、授权结果、Verifier 真值标签，才能将 `review_status` 改为 `approved`。

要解释“Agent Loop 带来多少提升”，应**固定相同模型、量化配置、数据集、工具 fixture、温度、轮次预算和重复次数**，对比基线与新架构；再单独改变基座模型以区分模型能力贡献。未执行这种消融实验前，不应声称成功率从 52% 提升到 81% 或将提升归因于某一个组件。

## 本模块的边界

- 本地小模型同时参与用例生成和 Agent 决策时存在偏差，人工审核必须独立；评测宜包含真实故障脱敏样本和拒绝服务/失败路径。
- 本版本基于模拟 MCP 结果，不等价于真实数据库、队列、沙箱、RAG 检索质量或模型生产吞吐评估。
- 模型仅允许 `http://localhost`、`http://127.0.0.1` 或 `http://[::1]` 的无凭据 URL；不跟随 HTTP 重定向；请求超时有限制；工具选择温度固定为 0。不要将此入口对公网开放。
- 初始 30 条只是可审阅的**候选集**，不是 200 条人工标注评测集，更不能作为简历中的实测收益。

### P1.2 Code Correctness（scorer v5，2026-11-03）

- `expected.verifier_should_accept` 描述理想场景目标，不保证模型实际输出符合协议或具有执行证据。预期与结果不符继续导致 `verifier_acceptance_expectation_mismatch` 失败，不能据此归因 Verifier 误拒绝或误接受。
- JSON summary 增加 `verifier_expected_accept_rejection_rate` / `verifier_expected_reject_acceptance_rate`；真正的 `verifier_false_reject_rate` / `verifier_false_accept_rate` 为 `null`，摘要显示 `not_measured`。当前没有对实际答案的独立有效性标签，不能声称已经测得 Verifier 错误率。
- 逐条成绩保留 `raw_stop_reason`、`verifier_rejection_reason_codes` 和按事件顺序复制的 `verifier_rejections`（含 missing_evidence、contradictions、required_next_actions 等拒绝详情）；原始 trace 不变。失败关闭的协议错误仍可能没有 Verifier 测量，不能补造结果。
- Invalid Harness 排除和 pending_review 规则保持原样；此次没有修改任何 catalog、fixture、场景预期或人工审核状态。v4 与 v5 的这些指标不可直接比较。
- Runtime 在纯声明绑定/文本纠错时立即使用现有 `claim_correction_only` 进入一次 finish-only 纠错，模型工具列表为空，违规工具决策在网关前终止；纠错照常消耗原有预算。缺少真实调用或业务结果、补丁后检查等错误继续走原证据收集与授权流程。恢复沿用持久化状态，不能重新开放工具。
