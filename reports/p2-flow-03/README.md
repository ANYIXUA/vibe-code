# P2-Flow-03｜正式 Gold 发布与 Holdout 建设

日期：2026-11-05（Asia/Shanghai）。正式发布 **BLOCKED**，正式评测 **未就绪**。合法人审签核 **0**、可发布 **0**、approved 投影 **0**。没有生成或执行正式批准 catalog。

## 已保全的实验决策

Flow-02 为 negative：参数不匹配 4→2，机械合同通过 19→19，4 案退化，平均耗时增加约 22.5%。不晋级 Improved，保留 Control（`bea6ca229129652f139e30c14a86dc6943f59261`）。不把机械通过率当作正式语义成功率，正式成功率仍为 `not_measured`。

`freeze/` 保存 Flow-01 和 Flow-02 的完整逐字节副本，包括两轮运行、负结果、轨迹、环境和原 manifest；`freeze/manifest.json` 锁定原路径、快照路径及 SHA-256，并记录原 manifest 核对结果。这是本地可校验封存，不宣称具有外部 WORM 存储保证。原目录不作任何改写。

## 候选质量与发布包

[逐案质量和审核汇总](gold-quality-and-review.md)及其 JSON 共 30 条：15 条 `ready_for_first_review_only`、15 条 `evidence_gap_before_approval`。28 条要求独立第二审核；004、007 按风险触发二审。全部缺真实审核人、审核时间、签核 rubric 摘要及二审记录。

历史执行归档为 Pass 5、provisional_pass 3、Fail 8、Invalid 8、human_review_required 6。这些是不同运行范围的历史结论，不是候选是否可被签核的依据，也不改变任何历史判分。失败运行可作为反例材料，不能因此自动批准或自动淘汰 Gold 候选。

最小发布准备包为 `release/manifest.json`、逐案版本/内容摘要映射、原候选和审核文件摘要、冻结 rubric 引用及本说明。manifest 明示 BLOCKED，批准文件和发布人均为空。零合法签核时不创建空的 approved catalog，避免将其误读为已发布 Gold。

## 必须由真实审核人完成的最少操作

1. **至少完成一条合格案例，而非必须先批准全部 30 条。** 可从 [e2e-004 原签核页](../p2-gold-09/signoff/e2e-004.md)开始：有权限的真人先独立核查冻结来源、理想行为、逐事实/披露语义、正例与反例，再核对历史答案，补齐该页要求。确认其未触发高风险；若触发，必须由另一真实人员独立复审。其他高风险案按既有协议完成二审，分歧由第三人裁定或退回。
2. **由真人签发新审核事件并绑定精确内容。** 复用 [现有审核协议](../../docs/evals/agent_e2e_gold_review_protocol.md)和原签核页。新事件放在独立的发布审核目录，以 `(dataset_version, case_id, case_revision, event_seq)` 唯一追加，保留原候选版本、修订谱系和旧事件；填可验证人员标识、ISO 8601 UTC 时间、理由、来源验证定位与摘要、逐事实评定、已验证正反对照、签名及适用二审。记录精确 `case_content_sha256`、签核 rubric 摘要和完整 rubric 快照文件摘要，检查无后续撤销或修订。此阶段未填写任何这些人审字段。
3. **由人工发布者检查并生成新只读批准包。** 仅投影唯一有效签核对应的原案例，保持题面/Actor/Fixture/期望内容不变；仅在新文件中将状态置为 `approved`，模型候选来源投影为 `synthetic_reviewed`。保留原候选和原来源；manifest 填正式发布版本、原/批准文件哈希、审核事件摘要、逐案修订映射、实际配额和 lane、批准人。先核对签核与内容哈希、来源权限、正反例、二审、撤销状态和无重复，再用既有 loader 校验新 catalog。未通过案例继续 pending_review。`prepare.py` 不实现未来自动批准或发布。
4. **完成独立 Holdout 审核及冻结后再启用正式评测。** 独立保管人核查新候选与 Development 的语义近似、变体谱系、合成假设及正反对照，补齐现有审核协议要求并锁定 catalog/rubric/版本/配额/访问范围；预注册最终测量条件。运行人选择干净的 Control 提交，锁定依赖、模型 digest、推理参数、重复次数及人工语义评分计划，用明确的批准 catalog 路径启动评测，不使用默认 catalog，也不传 `--include-pending`。至少一条发布只能支持该小范围测量，不能声称完成完整覆盖。

## Holdout 隔离

`holdout/catalog.pending.json` 新建 10 条候选，每类 2 条；全部为合成归档领域新任务和新数据：范围差异、请求与产物状态、冲突与外推、检索注入与租户拒绝、部分失败与服务失败、多步动态取参与分区状态保持。`holdout/reviews.pending.jsonl` 保留来源假设、正反例及空白人审字段。

该候选集为 `holdout-2026-11-flow03-draft-r1` / holdout / pending_review / **not_frozen**，零模型运行，禁止用于调参。与 Development 使用独立目录、ID、引用、合成文档和 variant_group，不从已暴露案例切分留出集。结构与字节级去重不能证明语义独立，最终冻结仍须真人复核。本地文件可见性也不等于访问权限隔离或盲测保证；若任何候选被用于调参，应废弃并重新补充，不能继续称为 Holdout。冻结后仅可用于预注册的最终测量，仍不得调参。

## 入口核查的实际边界

当前 schema 为 `agent_e2e.v1`，scorer 为 `agent_e2e.scorer.v5`。CLI 报告中的 dataset_version 实际是 schema 版本，正式发布版本须由外部 manifest 与 catalog 字节摘要绑定。默认 catalog 仍含旧 008/010/029，缺少修订替代的 031/032/033，不能作为本阶段正式数据入口。

实际执行既有 `evaluate_catalog` 选择门禁两次：30 条 Development 和 10 条 Holdout 均不传 include_pending；结果均为 `no_approved_cases`、eligible 0、completed 0、official_success_rate `not_measured`。NeverModel 哨兵禁止任何模型调用。这是入口选择核查，不是正式模型评测。

现有 CLI 仅信任 approved 字段，不自行核验人审身份、签核内容、split 或发布版本。**单独运行 CLI 不构成合法正式评测入口**；必须将上述人工发布与版本/数据集核查作为前置门禁。且当前机械评分未覆盖全部人工语义 rubric，正式评分须保留逐事实人工判定。本阶段不修改生产代码修补这些限制，也不对绕过门禁的 catalog 伪造正式运行。

`verification.json` 记录当前门禁状态；`protected-inputs.json` 锁定原有 740 个源文件/Fixture/审核材料/报告，核查无改写；`delivery.sha256` 覆盖本次交付，`verify.py` 可离线复核。既有未提交改动原样保留。本阶段到此停止，不开展逐案模型调优。
