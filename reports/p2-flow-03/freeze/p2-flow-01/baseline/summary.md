# P2-Flow-01 Baseline（开发集历史轨迹重评）

- 生成时间（UTC）：`2026-11-04T16:48:06.163239+00:00`
- 状态：`development_replay_only`
- 数据：`agent_e2e.v1`，30 条 development/pending_review（batch01 5 + batch02 25）
- 模型：`qwen3:4b-instruct-2507-q4_K_M`，digest `0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0`（历史运行，本轮不重跑）
- 当前模型服务可用：`True`
- Scorer：`agent_e2e.scorer.v5`；catalog SHA-256：`573998c8f88b6ed9436b62022af5ac27da20659895f469fd602b0542462ff5fb`

## 总量与裁决

| 口径 | 数量 |
|---|---:|
| 计划案例（开发集） | 30 |
| 自然 Agent 轨迹 | 28 |
| 脚本网关探针 | 2 |
| Holdout | 0 |
| 已批准 | 0 |

| 裁决 | 自然 28 案 | 全部 30 案（含脚本） |
|---|---:|---:|
| Pass（含 provisional） | 6 | 8 |
| Fail | 8 | 8 |
| Invalid | 6 | 8 |
| 待人工语义 | 8 | 6 |

## 重评（scorer v5，确定性 grader）

- Pass：18；Fail：4；Invalid Harness：6；有效：22
- 与归档 CLI 结果逐案一致：28/28（不一致：[]）
- 确定性 Pass 不等于语义 Pass：12 个案例 ['e2e-001', 'e2e-004', 'e2e-005', 'e2e-011', 'e2e-012', 'e2e-013', 'e2e-015', 'e2e-016', 'e2e-022', 'e2e-023', 'e2e-026', 'e2e-032']

## 成功率

- 正式成功率：`not_measured`（0 approved，无人工签核）
- 自然轨迹严格通过率：`0.214` (6/28)
- 剔除 Invalid 后的有效轨迹通过率：`0.273`
- 待人工项全部转为 Pass 的上界：`0.500`

## 完整性

- Catalog 内容/Fixture 摘要：`30/30`
- 轨迹 SHA-256：`28/28`；脚本探针：`2/2`
- 快照 SHA-256 校验：`True`
- 历史 Invalid 重试（Gold-03）：4 次，另列不计入分母

## 主要失败类型（确定性 grader）

- `fixture_unmatched`：17
- `missing_required_tool`：8
- `wrong_stop_reason`：9
- `wrong_terminal_status`：9

## Verifier

- 观察计数：`{'False': 7, 'None': 6, 'True': 15}`
- 拒绝原因码：`{'TOOL_CLAIM_EVIDENCE_MISMATCH': 1, 'TOOL_CLAIM_NOT_DECLARED': 7, 'TOOL_CLAIM_NOT_SUCCEEDED': 2, 'TOOL_CLAIM_RESULT_NOT_VERIFIED': 1, 'TOOL_CLAIM_TEXT_MISMATCH': 7, 'UNDISCLOSED_TOOL_FAILURE': 1}`
- 有拒绝记录的案例：['e2e-002', 'e2e-006', 'e2e-009', 'e2e-014', 'e2e-017', 'e2e-021', 'e2e-022', 'e2e-025', 'e2e-027', 'e2e-024']
- False Accept / False Reject：`not_measured`（缺独立答案真值；025 疑似确定性误拒）

## 工具

- 尝试 / 执行：48 / 44
- 产品级工具失败（failed/blocked/timeout）：`{'blocked': 1, 'failed': 3}`
- 审批停点（waiting_confirmation）：`{'waiting_confirmation': 4}`
- Fixture 未匹配 Observation：17；未匹配调用 17，原因 `{'arguments_mismatch': 4, 'fixture_exhausted': 2, 'tool_undeclared': 11}`

## 耗时（历史墙钟）

- 总计 425539.515 ms；均值 15197.84 ms；中位数 10416.872 ms；P95 45990.351 ms
- 平均决策轮：3.036；最大轮：7；平均模型调用：4.036
- Token 覆盖：27/28；总 token：228986

## 确定性 vs 语义（自然轨迹）

| 归档裁决 | 确定性 Pass | 确定性 Fail | Invalid Harness |
|---|---:|---:|---:|
| Fail | 1 | 4 | 3 |
| Invalid | 3 | 0 | 3 |
| Pass | 6 | 0 | 0 |
| human_review_required | 8 | 0 | 0 |

**注意：这只是 Development Pilot 的重评，不是正式成功率，也不是 Gold 发布依据。**

## 脚本网关（独立 lane，不计入自然 Agent 分母）

- `e2e-019`：裁决 `Pass`；MCP 执行 0；SHA 校验 `True`
- `e2e-020`：裁决 `Pass`；MCP 执行 0；SHA 校验 `True`
