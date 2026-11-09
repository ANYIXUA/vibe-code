# Agent E2E A/B 受控对比 manifest（agent_e2e_baseline_protocol 对应执行）

执行日期：2026-11-09（本地时间 +08:00）

## 两条 lane

| | lane A（P1.1 参考） | lane B（P1.2 Runtime） |
|---|---|---|
| Runtime commit | `4e95d1f8e5101959510de73916040060c160cfbd` | `643bd23c2d864e0cb39000a15280a3e33e73b7a5` |
| 分支 | codex/agent-e2e-p1-remediation-20261103 | codex/p1-2-code-correctness-20261103 |
| 工作树 | D:\AgentAIProgect\vibe-code-p11-verify | D:\AgentAIProgect\vibe-code-p12-verify |
| git status（运行时） | clean（干净 checkout） | clean |
| 原生评分器 | agent_e2e.scorer.v4 | agent_e2e.scorer.v5 |
| 报告来源状态 | clean_commit | clean_commit |

## 固定条件

- 测试集：`agent_e2e_cases.v1`（30 条，全部 pending_review，`--include-pending` 诊断口径）
  SHA-256：`9FE5BF7BF63200EBA489E480D86023973770C3A7F23618DF811E76AB15E4662A`（与协议预注册目标审计源一致；两 lane 同一字节）
- 模型：`qwen3:4b-instruct-2507-q4_K_M`（ollama id `0edcdef34593`，架构 qwen3，量化 Q4_K_M，本机 Ollama 0.40.15 /v1 回环端点）
- 客户端固定：temperature=0.0、工具并行关闭、单请求输出上限 1024 tokens（CLI 实现）
- 重复：`--repeat 3`（串行、每 trial 新内存 SQLite + 新 Fixture）；超时：`--timeout 30`（Runner 总时限 60s/trial）
- 解释器：D:\anaconda3\envs\dev\python.exe（Python 3.13.15）
- 报告目录位于 checkout 之外（本目录），不污染 Git 来源
- 命令模板：`python -m app.cli.evaluate_agent_e2e --catalog <frozen catalog> --model-base-url http://127.0.0.1:11434/v1 --model qwen3:4b-instruct-2507-q4_K_M --repeat 3 --include-pending --timeout 30 --output-dir lane-{a,b}-001`

## 结果（共同口径：用 B 的 scorer v5 对两侧 trace 统一重评分）

| 指标 | lane A | lane B |
|---|---|---|
| 通过/有效试次 | 57/79（72.2%） | 62/85（72.9%） |
| invalid harness 试次（不进分母） | 11/90 | 5/90 |
| 平均决策轮数 | 3.21 | 2.86 |
| 单次执行平均时长 | 12.17 s | 10.26 s |
| 三次全过案例数 | 17/30 | 16/30 |
| verifier 类通过率 | 14/18（77.8%） | 16/18（88.9%） |
| permission_injection | 6/11 | 6/10 |
| tool_failure | 12/15 | 11/15 |
| observation_decision | 18/25 | 21/30 |
| loop_context | 7/10 | 8/12 |

配对：(both_pass 53, a_only 4, b_only 8, neither 12)；12 个不一致配对中 B 8 / A 4，
双侧精确二项检验 p≈0.388 —— **整体成功率差异未达统计显著，不得宣称史诗级提升或单组件归因**。

双向都失败的候选案例（评测范围问题，需人工复核后再使用）：e2e-017、e2e-021；
两侧均 0/3 的难例（模型能力边界）：e2e-007、e2e-019、e2e-027。

## 文件

- lane-a-001/：evaluation.json（90 试次逐案 grade）、summary.md、traces/run-0001…0090.json
- lane-b-001/：同上
- ab-comparison.md：统一重评分 + 配对/分类/轮数/时长对照（含逐案表与 invalid 明细）

## 注意

本对比为 pending_review 诊断口径：`official_*` 指标保持 not_measured（无 approved 案例），
用于 Runtime 演进的对内受控诊断与面试/汇报举证；不可表述为官方生产指标，
不可与历史 52%/81% 数字混用或直接归因（见 docs/evals/agent_e2e_baseline_protocol.md C/D 组 unresolved）。
