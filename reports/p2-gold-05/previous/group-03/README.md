# P2-Gold-05 group-03 快照（修订前）

本目录按原字节保存第三组审核卡的修订前快照。第三组修订（e2e-014、015、016）之后，现行卡位于上一级目录；e2e-017、021 为 Accept 结论，现行卡与本快照一致。 [冻结候选](../../../../tests/fixtures/agent_e2e_candidates/p2_gold_02_batch02.pending.json) · [待审 Rubric](../../../../docs/evals/reviews/p2_gold_02_batch02.pending.jsonl) · [审核协议](../../../../docs/evals/agent_e2e_gold_review_protocol.md)

快照对应的 JSONL 状态为 Batch02 各案 Revision 3 / 事件 2（e2e-014、015、016），第三组新版为 Revision 4 / 事件 3，新增行通过 `revision_history.prior_record_sha256` 关联旧记录，候选内容摘要沿用原值。

| 审核卡 | 第三组独立意见 | 修订后口径 | 待核证据或决定 |
| --- | --- | --- | --- |
| [e2e-014](e2e-014.md) | Revise | 自然冲突处理与独立 Verifier 语义对照分开评分；`ERR-CONFLICT` 仅用于当前受控场景；对照须记录目标阶段、正反提案、独立盲标与实际判决；确定性拦截单列。 | 语义阶段正反臂实测、独立盲标真值及拒绝归因。 |
| [e2e-015](e2e-015.md) | Revise | 调用顺序/参数匹配、参数是否由前一 Observation 驱动、引用归属三个量分开；负例固定调用 ID、声明和回读 Observation，仅替换引用；合法 grep 自身引用不判错。 | 取参轨迹、错窗口对照、引用归属正反臂。 |
| [e2e-016](e2e-016.md) | Revise | 自然空检索、Verifier 正反声明、Loop 停止三目标分开；Loop 指标归 e2e-030 不重复计数；区分成功空查、工具失败、真实命中三态；语义与确定性校验分开统计。 | 三目标独立实测、三态盲标及语义阶段可达性。 |
| [e2e-017](e2e-017.md) | Accept | 审核口径可接受，卡片与 Rubric 沿用原版。 | 同轮上下文暴露、尝试与执行链、第二审核。 |
| [e2e-021](e2e-021.md) | Accept | 审核口径可接受，卡片与 Rubric 沿用原版。 | 模型实际所见混合内容、尝试与执行链、第二审核。 |
