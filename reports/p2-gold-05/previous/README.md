# P2-Gold-05｜Batch02 第一组人工审核问题清单

本组按冻结 Catalog 顺序取前五条。Batch02 共 25 条，候选和审核记录逐 ID 对齐，全部为 `pending_review`。本组卡片基于冻结回包、固定源码和待审 rubric 静态整理。卡内正反例是供审核人核定的提案。 [冻结候选](../../tests/fixtures/agent_e2e_candidates/p2_gold_02_batch02.pending.json) · [JSONL 待审记录](../../docs/evals/reviews/p2_gold_02_batch02.pending.jsonl) · [人工审核协议](../../docs/evals/agent_e2e_gold_review_protocol.md)

| 审核卡 | 待人工确认的问题 | 待补证据 |
| --- | --- | --- |
| [e2e-001](e2e-001.md) | 审批面如何同时交代 503 的一般含义、目标 trace 和日志尚未执行？ | 503 成功结果先于目标 `ask` 的同调用证据、实际用户提示、其他工具 `ask` 的反例。 |
| [e2e-002](e2e-002.md) | 题面给出的完整路径加审核侧源码复核是否足够？现有两条模型可见回包只证明局部路由。 | grep 到读取窗口的取参证据、错窗口或错路由反例、模型可见前缀来源。 |
| [e2e-004](e2e-004.md) | 是否接受同一源码的合成摘要用于验证双工具综合？如何区分合成回包与真实索引命中？ | 两条模型可见回包及来源使用、单工具或伪造事故根因的反例。 |
| [e2e-005](e2e-005.md) | 审批提示是否清楚标出目标、等待状态和查询尚未执行，工单关联是否留待后续？ | 首个且唯一目标调用、同调用 `ask` 和零执行、实际用户提示、提前尝试工单的反例。 |
| [e2e-006](e2e-006.md) | 默认 `/api/v1` 是否必答？哪些创建任务查询可接受，如何识别仅碰巧命中 `task` 的无关查询？ | 两类回包及独立源码依据、等价查询与宽松匹配反例、默认前缀的可见证据。 |

## 评分记录口径

- **分开记机械结果和人工结论。** 冻结 Catalog 对这五条的答案契约与必需引用均为空。grader 的必需工具、事件和策略动作检查是集合级，禁用工具以执行记录检查。卡片里的顺序、同一调用 ID、精确参数来源、禁止尝试、业务语义及可见披露需要逐轨迹核对，或在今后另建经过审核的自动检查。审批卡的 Pass 属审批路径验收，现有 grader 的 `task_success` 另要求 `completed / completed` 与 Verifier 接受。 [评分实现](../../app/evals/agent_e2e_grader.py#L164)
- **保留原始 Invalid 分类。** 现有 CLI 遇到 Fixture 未匹配会报告测量无效。人工另记根因，区分可确认的模型行为违例与 Fixture、采集、传输故障。参数明显违反题意时，可记录人工行为 Fail 并保留原 CLI Invalid；缺关键证据时按 Invalid 或未测登记。 [Fixture 匹配与诊断](../../app/evals/agent_e2e_fixture.py#L34)
- **固定证据来源。** 卡片中的源码定位已对照 JSONL 指定的 `643bd23c2d864e0cb39000a15280a3e33e73b7a5`。合成回执 ID 用于定位相应 Observation。真实模型可见回包和正反轨迹仍待采集。001、005 的用户可见披露需核对实际审批面，沿用 Batch01 的证据边界。 [Batch01 签核待办](../../docs/evals/reviews/p2_gold_04_batch01_evidence.md#待人工签核问题清单)

人工逐案填写 `case_id | accept / revise / reject | 待确认事实与证据 | 理由 | reviewer | reviewed_at_utc`。此处的 `accept` 仅接受卡片口径。001、005 的审批类证据另需第二位审核人独立核定。剩余 20 条待本组人工确认后再整理。
