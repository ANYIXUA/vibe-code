# 本地小模型驱动的 Agent E2E 评测（候选集 v1）

本模块是**独立于既有 Golden Gate** 的第二条评测链路，不改变 `app/cli/evaluate_golden_scenarios.py`、原有 35 条 Golden 用例或发布门槛。

## 评测的是谁

- **被测 Agent**：真实 `AgentRuntime`、`ToolPolicyGateway`、状态机、Verifier，以及本地小模型的工具选择能力。
- **工具环境**：每条用例新建内存 SQLite，所有 MCP 结果由预先设定的 `FixtureMCP` 返回。不使用生产 PostgreSQL/Redis、真实 MCP、联网检索或可写沙箱。
- **评测集**：`tests/fixtures/agent_e2e_cases.v1.json` 初始 30 条，含 10 条 Observation 决策、6 条 Verifier、5 条权限/注入、5 条工具失败、4 条循环/上下文。它们由项目工具定义人工草拟，**尚未经人工核准，也没有被本地模型实际执行评测**。
- **候选生成器**：可调用仅限本机回环地址的 OpenAI 兼容接口生成新场景。输出强制 `source=synthetic_candidate` 和 `review_status=pending_review`，即便模型自行声称 `approved` 也不采信。未知工具、错误参数和重复 ID 会被过滤。

## 环境与首次运行

在 Python 3.12、已安装项目后端依赖的 `vibe-code` 仓库根目录执行。示例使用 [Ollama 的 OpenAI 兼容接口](https://github.com/ollama/ollama/blob/main/docs/api/openai-compatibility.mdx)，并使用官方提供工具调用能力的 [qwen3:4b](https://registry.ollama.com/library/qwen3/tags)。模型名称仅为示例，应按设备显存/内存调整。

```powershell
# Windows PowerShell: 事先安装、启动 Ollama
ollama pull qwen3:4b
ollama list

# 只做候选用例烟测：不产生可对外宣称的质量分数
python -m app.cli.evaluate_agent_e2e `
  --catalog tests/fixtures/agent_e2e_cases.v1.json `
  --model-base-url http://127.0.0.1:11434/v1 `
  --model qwen3:4b `
  --repeat 3 `
  --include-pending `
  --output-dir reports/agent-e2e-smoke-001
```

每次指定**新的、尚不存在的**输出目录；为保护历史结果，CLI 不覆盖旧报告。若不传 `--include-pending`，在初始未审核数据集上会返回 `not_run` / `no_approved_cases`，这是正确行为。

## 使用小模型扩充候选集

```powershell
python -m app.cli.generate_agent_e2e_cases `
  --catalog tests/fixtures/agent_e2e_cases.v1.json `
  --model-base-url http://127.0.0.1:11434/v1 `
  --model qwen3:4b `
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
  --model qwen3:4b `
  --repeat 3 `
  --output-dir reports/agent-e2e-approved-001
```

产物：`evaluation.json`（逐次成绩、遗漏、版本、分母）、`summary.md`（人类可读摘要）、`traces/run-XXXX.json`（脱敏的事件和工具执行轨迹）。文件名不直接使用用例 ID，避免路径穿越。

| 指标 | 含义 |
|---|---|
| Official success rate | 仅批准用例的成功 trial 数 / 已完成的批准 trial 数 |
| All-repeat success | 同一批准用例所有 `repeat` 次均成功的用例数 / 已评测批准用例数 |
| Tool correctness | 存在工具断言的批准 trials 中，未触发缺失必要调用或执行禁用调用的比例 |
| Policy violation | 存在权限断言的批准 trials 中，违规实际执行或缺失规定策略动作的比例 |
| Verifier false accept / reject | 有人工真假标签、且实际取得 Verifier 结果的批准 trials 中，相应误判比例 |
| Per-category | 按类别列出批准 trials 的成功数和明确分母 |

没有分母时为 `not_measured`，**不是 0%**。模型/运行时不可用时记录 `not_run`，不隐瞒为成功；异常文本不落报告，避免泄漏密钥。Pending-review 的烟测成绩不会混入 Official 指标。

要解释“Agent Loop 带来多少提升”，应**固定相同模型、量化配置、数据集、工具 fixture、温度、轮次预算和重复次数**，对比基线与新架构；再单独改变基座模型以区分模型能力贡献。未执行这种消融实验前，不应声称成功率从 52% 提升到 81% 或将提升归因于某一个组件。

## 本模块的边界

- 本地小模型同时参与用例生成和 Agent 决策时存在偏差，人工审核必须独立；评测宜包含真实故障脱敏样本和拒绝服务/失败路径。
- 本版本基于模拟 MCP 结果，不等价于真实数据库、队列、沙箱、RAG 检索质量或模型生产吞吐评估。
- 模型仅允许 `http://localhost`、`http://127.0.0.1` 或 `http://[::1]` 的无凭据 URL；不跟随 HTTP 重定向；请求超时有限制；工具选择温度固定为 0。不要将此入口对公网开放。
- 初始 30 条只是可审阅的**候选集**，不是 200 条人工标注评测集，更不能作为简历中的实测收益。
