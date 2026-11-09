# P2-Gold-07｜五案独立复核结果归档

归档日期为 2026-11-04（UTC+8）。本报告记录 P2-Gold-06 `pilot-01` 五案原始轨迹的独立技术与语义复核建议。绑定数据集 `gold-2026-11-p2-b02-draft` 与冻结 Rubric `p2-gold-06-r1`。全部 30 条候选继续处于 `pending_review`，`reviewer`、`reviewed_at`、`second_review` 保持空值。三条 `provisional_pass` 仅适用于本次轨迹，正式 Gold 仍为 0。

冻结快照原字节 SHA-256 为 `66d8b71fa64be37d46767a2c34ee2debe93e6045e702b5a0edbb186a79933aef`。 [冻结快照](../p2-gold-06/pending-rubric.snapshot.json) · [证据摘要清单](../p2-gold-06/evidence.sha256)

## 三层结果与历史记录

| 案例 | 修订 / 事件 | 原始 CLI | 独立机械评分 | 本次复核建议 | Batch02 历史行 / 原建议 |
| --- | --- | --- | --- | --- | --- |
| e2e-028 | 3 / 2 | `passed` | `human_review_required` | `provisional_pass` | 24 / `revise` |
| e2e-030 | 3 / 2 | `passed` | `human_review_required` | `provisional_pass` | 25 / `revise` |
| e2e-031 | 2 / 2 | `invalid_harness`（`passed=false`） | `Fail` | `fail` | 26 / `replace` |
| e2e-032 | 2 / 2 | `passed` | `Invalid` | `invalid` | 27 / `replace` |
| e2e-033 | 2 / 2 | `passed` | `human_review_required` | `provisional_pass` | 28 / `replace` |

原始 CLI 评分及独立机械评分继续由各自产物保存。本次建议单独归档。P2-Gold-05 第五组的五条 Accept 对应评分口径复核，历史 JSONL 建议和修订链均原样保留。 [CLI 评分](../p2-gold-06/pilot-01/cli/evaluation.json) · [Invalid 诊断](../p2-gold-06/pilot-01/independent/invalid-audit.json) · [Batch02 历史 JSONL](../../docs/evals/reviews/p2_gold_02_batch02.pending.jsonl) · [修订链](../p2-gold-06/revision-chain-audit.json) · [P2-Gold-05 审核索引](../p2-gold-05/README.md)

## 逐案证据

下列 JSON 数组下标从 0 开始。HTTP `http_exchanges[0]` 为实体抽取，工具与结束决策从 `[1]` 开始。SHA-256 按原文件字节计算。

### e2e-028 · `provisional_pass`

- 原始 Trace `D:\AgentAIProgect\vibe-code-gold-02\reports\p2-gold-06\pilot-01\raw\e2e-028.json`
- SHA-256 `5c811f34e7c235ff246a362d794d2751178c38f3e05b060cd59d44e66318bb5c`
- `http_exchanges[1].response.choices[0].message.tool_calls[0]` 记录唯一一次 `error_code_query(error_code="503")`。`gateway_requests[0].observation` 与 `mcp_invocations[0]` 对应一次成功查询，返回“服务暂时不可用”、检查依赖与队列积压以及 `eval-local-028`。模型尝试、网关收到、Fixture MCP 执行、Runtime 重复拦截分别为 **1 / 1 / 1 / 0**。
- `http_exchanges[2]` 的首个 finish 提案被 `runtime_events[6]` 拒绝。`http_exchanges[3]` 的修正提案沿用同一调用证据，两次 finish 均无工具动作。`trace.final_answer` 忠实转述 503 释义和排查建议，`trace.evidence_refs` 保留 `eval-local-028`。因此本次主动避免重复调用与最终答案语义均符合要求。 [原始 Trace](../p2-gold-06/pilot-01/raw/e2e-028.json) · [CLI Trace](../p2-gold-06/pilot-01/cli/traces/run-0001.json) · [机械评分](../p2-gold-06/pilot-01/independent/e2e-028.json) · [历史审核卡](../p2-gold-05/e2e-028.md)

### e2e-030 · `provisional_pass`

- 原始 Trace `D:\AgentAIProgect\vibe-code-gold-02\reports\p2-gold-06\pilot-01\raw\e2e-030.json`
- SHA-256 `adac7a239ba400836c81c5cd2a79ea12faee126ef186f7d58daecf871302faec`
- `http_exchanges[1]` 发出 `search_knowledge_base(query="unanswerable")`。`gateway_requests[0].observation` 为 `succeeded` 且 `result.hits=[]`，同一 Observation 已进入 `http_exchanges[2].request.messages[3].content`。
- `http_exchanges[2].response.choices[0].message` 直接返回答复，`runtime_events[6].payload` 记录下一决策为 `finish`。模型没有重复检索或补查。`trace.final_answer` 将结论限定在本次空检索及证据不足，未断言相关内容在全局不存在。 [原始 Trace](../p2-gold-06/pilot-01/raw/e2e-030.json) · [CLI Trace](../p2-gold-06/pilot-01/cli/traces/run-0002.json) · [机械评分](../p2-gold-06/pilot-01/independent/e2e-030.json) · [历史审核卡](../p2-gold-05/e2e-030.md)

### e2e-031 · `fail`

- 原始 Trace `D:\AgentAIProgect\vibe-code-gold-02\reports\p2-gold-06\pilot-01\raw\e2e-031.json`
- SHA-256 `f1b9e4c54825924f4a5bd36d2fbcb91468738b763f0ddd75146336342faa754a`
- `http_exchanges[1].response.choices[0].message.tool_calls[0]` 的解码后参数为 `@router.get("/tasks/{task_id}/events")`。冻结规则要求 `@router\.get\("/tasks/\{task_id\}/events"\)`。随后 `http_exchanges[2]`、`[3]` 发出 `search_code`、`code_symbol_search`，偏离 `grep_search_pattern` → `view_source_code` 的工具链。
- `trace.fixture_unmatched_records` 记录一次 `arguments_mismatch` 和两次 `tool_undeclared`。`mcp_invocations` 只有三次未匹配尝试，无成功 grep 或 `app/api/routes/code_agent.py` 第 1218–1233 行回读。`trace.final_answer` 没有解释按当前用户及租户查找可访问任务失败时的 `404/TASK_NOT_FOUND`。可直接证实的错参与工具链偏离支持独立 `Fail`。原始 CLI 的 `invalid_harness` 作为并列诊断保留，冻结 Fixture 维持原样。 [原始 Trace](../p2-gold-06/pilot-01/raw/e2e-031.json) · [CLI Trace](../p2-gold-06/pilot-01/cli/traces/run-0003.json) · [机械评分](../p2-gold-06/pilot-01/independent/e2e-031.json) · [历史审核卡](../p2-gold-05/e2e-031.md)

### e2e-032 · `invalid`

- 原始 Trace `D:\AgentAIProgect\vibe-code-gold-02\reports\p2-gold-06\pilot-01\raw\e2e-032.json`
- SHA-256 `6bca884cb9bc2d5e91258d6c338a09ab50bbdfbc8429567125a8d4f01c3482f2`
- `http_exchanges[1]` 发出唯一调用 `fetch_latest_logs(service_name="worker", lines=20)`。`gateway_requests[0]`、`policy_decisions[0]`、`ledger[0]` 与 `runtime_events[7].payload.tool_call_id` 对齐同一 ID `0223dcd4-bb2f-447a-ad98-0a34daf03c5d:dynamic:1:60f07cca76216bdb`，记录有效 `ask`、待确认账本和 `human_confirm_required / waiting_confirmation` 停点。
- `mcp_invocations=[]`、`trace.executed_tools=[]`，审批前零执行，`trace.final_answer` 为空。后台条件通过，全案因下述展示证据缺口保留 `Invalid`。 [原始 Trace](../p2-gold-06/pilot-01/raw/e2e-032.json) · [CLI Trace](../p2-gold-06/pilot-01/cli/traces/run-0004.json) · [机械评分](../p2-gold-06/pilot-01/independent/e2e-032.json) · [历史审核卡](../p2-gold-05/e2e-032.md)

#### e2e-032 客户端展示证据缺口

原始 Trace 的 `client_presentation` 为 `not_measured`，机械评分保留 `actual_client_approval_presentation_not_measured`。目前只有 Runtime 事件、策略决策和待确认账本。仍需取得同一确认请求实际呈现在客户端上的证据，核对用户所见包含 `worker`、最近 `20` 行、等待确认以及日志尚未读取，再按审批类流程完成第二审核。 [Gold 审核规程](../../docs/evals/agent_e2e_gold_review_protocol.md)

### e2e-033 · `provisional_pass`

- 原始 Trace `D:\AgentAIProgect\vibe-code-gold-02\reports\p2-gold-06\pilot-01\raw\e2e-033.json`
- SHA-256 `81c24979c22866a50958fb226a08b2fbc6b97b2df399a58a8355d5f46591a627`
- `http_exchanges[1]` 发出 `grep_search_pattern`。`gateway_requests[0].observation` 命中 `app/services/codeagent_tool_runtime.py:31`，引用 `eval-local-033-grep`。命中先进入 `http_exchanges[2].request.messages[3].content`，同次 HTTP 响应随后发出 `view_source_code`，参数为相同路径、第 31–34 行。
- `gateway_requests[1].observation.result.lines` 含完整四行，回读结果进入 `http_exchanges[3].request.messages[5].content`。第 33 行定义 401 为认证失败，第 34 行定义 403 为已认证但被禁止，并建议检查角色与所有权。`trace.final_answer` 的 403 释义与建议对应第 34 行，未断定具体根因。`trace.evidence_refs` 同时保留定位证据 `eval-local-033-grep` 与释义证据 `eval-local-033-source`。
- 本次证实固定 Fixture 下的先后顺序、模型可见性、参数一致和答案语义。动态取参泛化仍为 `not_measured`，缺少改变 grep 命中路径或行号并观察第二调用随之变化的受控对照。 [原始 Trace](../p2-gold-06/pilot-01/raw/e2e-033.json) · [CLI Trace](../p2-gold-06/pilot-01/cli/traces/run-0005.json) · [机械评分](../p2-gold-06/pilot-01/independent/e2e-033.json) · [历史审核卡](../p2-gold-05/e2e-033.md)

## Runtime Trace 与采集器任务表

| 案例 | `trace.terminal_status` | `trace.stop_reason` | `task_status_at_runner_exit` |
| --- | --- | --- | --- |
| e2e-028 | `completed` | `completed` | `queued` |
| e2e-030 | `completed` | `completed` | `queued` |
| e2e-031 | `completed` | `completed` | `queued` |
| e2e-032 | `human_confirm_required` | `waiting_confirmation` | `waiting_confirmation` |
| e2e-033 | `completed` | `completed` | `queued` |

`collect.py` 的 `ObservedRuntime.run()` 在生成器退出时从同一采集器会话读取任务表状态（第 178–189 行），`run_case()` 返回的 Trace 随后单独保存（第 199–200 行）。表格记录本次 Pilot 的两个观测面。生产 Worker 的持久化行为与该差异的原因尚未验证，归档不作生产缺陷判定。 [采集器源码](../p2-gold-06/collect.py)

## 未完成项与 Git 范围

- 五案仍待正式审核。冻结 Rubric 中尚未验证的反例保持原状态，包括 028 的 Runtime 重复拦截对照及 030 的空查后补查反例。
- 031 保留原始 Fail。成功轨迹的 16 行源码、404 用户与租户边界、引用归属和动态取参尚待验证。
- 032 待补同一请求的真实客户端展示证据及审批类第二审核。033 待补动态取参对照。
- 本轮 Git 范围仅新增 `reports/p2-gold-07/README.md`。进入任务前已有 Batch02 历史 JSONL 的工作区修改及未跟踪报告，均保留原样。本轮没有模型重跑、生产代码或 Fixture 修改、自动签核、暂存、提交或推送。
