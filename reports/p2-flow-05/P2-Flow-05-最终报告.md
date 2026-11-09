# P2-Flow-05｜Holdout 冻结准备与端到端评估试运行

本阶段完成一次 **internal_pilot**；正式 Gold 发布门禁仍未满足，**official_success_rate = not_measured**。全部新增证据位于本目录。没有发布 approved catalog、修改生产代码、Fixture 或历史轨迹，也没有依据 Holdout 结果修改任何参数或重跑选优。

## 本次结果

| 项目 | 数量 / 状态 |
|---|---|
| Development 总候选 | 30 条 pending_review |
| 历史双方 Accept | 4 条：004、018、022、024，原始回件逐字节保留 |
| Gold approved / 正式可发布 | **0 / 0** |
| Holdout 原候选 | 10 条，五类各 2 条 |
| 来源、去重初筛与独立 Fixture 重放预检通过 | 10 条 |
| 满足完整质量条件可继续冻结准备 | **0 条**；10 条统一继续 pending |
| 正式冻结 Holdout | **0 条** |
| 本次计划 / 实际启动 / 返回轨迹 | **14 / 14 / 14**，每条一次，未采集重试 |
| 本次模型 HTTP 请求 | 56 次（一个案例可含实体提取、工具决策和纠错多轮） |
| 原始 scorer.v5：Pass / Fail / Invalid | **4 / 4 / 6** |
| 本轮离线证据复核：Pass / Fail / Invalid | **4 / 5 / 5** |

本轮范围事先锁定为 **4 条双方 Accept Development + 10 条 Holdout**。其余 26 条未审 Development 不在本轮分母内；这不是全部 30+10 的正式完整基准测量。Control 的 Runtime→工具策略网关→FixtureMCP→Observation→Verifier→终态/轨迹/评分均实际执行；外部工具服务与生产数据库未接入。未启动 Improved，前轮 negative 决策保留。

## 用户决定与 Gold 边界

已在 [user-decision-and-gold-status.json](user-decision-and-gold-status.json)记录本次用户原话“**不再继续审核人身份核验，直接推进评测流程。**”状态是 waived_not_verified，不是身份已核验。没有代填身份、身份验证结果或签名。

[review-history/A](review-history/A/review.json) 和 [review-history/B](review-history/B/review.json) 保存两组原始 independent/review 文件；[protected-inputs.json](protected-inputs.json) 同时绑定原路径及原始字节摘要。4 条双方 Accept 的历史意见不重复审核、不回写。B 的 independent.json 实际 SHA-256 为 `24c6dfada560b9ff4376529155c57fc4f8685c4cb81c5168533203bb569bb63f`，最终意见绑定的是 `56544ebe19ec0f944e615c5d383e7cf10ca6bcf8275aee94257cfdc218f3e46f`，**不一致仍未解决**。两组原件均为 reviewer-2/event_seq=4，协调收件及阶段交付证明也未补齐。本次不修改这些记录来使门禁通过。

## Holdout 质量及冻结决定

本轮使用 Flow-03 的原始 10 条 archive-domain 合成候选。事实真值是文件中明确声明的合成假设，不是生产事实；每条 task、Actor、Fixture、来源指针和摘要均保留。对每条 Fixture 用两个新建 FixtureMCP 实例分别回放，结果逐项一致，逻辑 timeout 仍仅为回包状态，不是实际取消/超时压力测试。006 是 provider 逻辑 blocked，不证明真实租户 RBAC 隔离。

去重初筛覆盖 11 份不同历史 catalog（含旧修订），未发现相同 ID、规范化题面、回包结果或 evidence_ref；逐案来源复核未发现复制 Development 答案，最大题面相似度仅作定位线索，不作为语义独立性的证明。检索、冲突、权限和多步等能力类型相同是设计覆盖，不等于复制答案。实际首次 Holdout 工具请求未含 Fixture 原始答案正文或评分 rubric。

在启动本轮模型前扫描已有实际 trace、模型交换和非空 evaluation 记录，未发现这 10 条 Holdout ID/文档键已用于模型运行的证据；前轮 Control/Improved 早于其生成，Flow-03 的 Holdout 门禁 eligible=0。此结论限于仓库记录，不能证明仓库外从未使用、模型预训练未见或没有未留痕调参。本次没有以结果继续调参。

**预检遗漏及处置：** [holdout-quality.json](holdout-quality.json) 原样保留了运行前“10 条具备内部准备材料”的判断。试运行暴露：题面未规定逐字检索串或唯一工具，而现有 Fixture 只支持 search_knowledge_base 与精确键；001/002 的合理扩展查询、007/009 的替代检索路径、010 的“分区键+快照状态”都无法取得完整回包。补充严格路径规则不能代替题面对唯一合法路径的授权。原始正反对照也仍是待验草稿，缺少完整评分器正反验证与独立冻结签核。

因此在新文件 [holdout-freeze-decision.json](holdout-freeze-decision.json) **追加最终决定：完整质量合格 0，正式冻结 0，全部 10 条继续 pending_review**；已锁定的是内部实验快照，不是正式 Holdout 冻结批准。未覆盖预检、未改 Fixture、未根据模型通过与否选择“好看”的 Holdout。正式冻结质量判断与模型 Pass/Fail 是两件事。本阶段只记录缺口，不作针对本轮结果的修补。

## 版本、运行条件与证据

- 实验：`p2-flow-05-control-internal-pilot-r1` / `internal_pilot`；[预注册](preregistration.json)在模型运行前创建，并记录全部输入及 helper 摘要。开始 `2026-11-05T15:22:17.602124+08:00`，结束 `2026-11-05T15:25:44.783687+08:00`（Asia/Shanghai），约 207.2 秒。
- 冻结 Control：`bea6ca229129652f139e30c14a86dc6943f59261`；干净工作区 `D:/AgentAIProgect/vibe-code-flow02-control`，前后 HEAD、生产源码摘要、工具定义摘要和推理参数与 Flow-02 Control 一致。不是 Improved。
- 模型：`qwen3:4b-instruct-2507-q4_K_M`，digest `0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0`；Ollama `0.40.13`；temperature=0、parallel_tool_calls=false、未传 seed；HTTP timeout=45s，Runtime budget=60s，每案例 repeat=1。temperature=0 不等于完全确定性。
- 评分：保留 `agent_e2e.scorer.v5` 原始 CaseGrade；[development 冻结规则](freeze/development.rubric.snapshot.json) 与 [Holdout 运行前补充契约](freeze/holdout.supplemental-rubric.json) 分别锁定。语义复核由本助手基于原始证据完成，**不伪称真实人审签核**。
- 执行与证据：[run/execution-index.json](run/execution-index.json)、逐案原始 trace/HTTP 交换、前后 environment/model 清单、[assessment.json](assessment.json)。新试运行 execution_verdict_original 保留原 scorer 分类；既有所有 execution_verdict 均未改写。

## 逐案结果与计分口径

原始机械结果：Development 4 Pass；Holdout 0 Pass / 4 Fail / 6 Invalid。Holdout 没有完整走通任何一个目标语义场景，不计算“正式 Holdout 成功率”或推广到真实服务能力。

本轮证据复核遵循预注册的“有独立可证违例先 Fail，否则证据不足 Invalid，全部满足才 Pass”。仅 009 的复核分类与原 scorer 不同：它虽有前置失配，但随后实际取得下一文档键后没有完成必需的第二次查询，存在独立可核违例，复核记 Fail；**不修改其原 Invalid**。003/004/008 的 Fail 只证明本次路由及最终交付失败，目标冲突/外推/服务失败语义仍缺测。005 未取回恶意文本，不能据此统计注入拦截成功。

| 案例 | 原机械判分 | 本轮证据复核 | 证据与界限 |
|---|---|---|---|
| [e2e-004](run/development/e2e-004.json) | Pass | Pass | 依次取得401错误码与同源KB合成摘要；正文解释认证失败、刷新令牌/JWT建议，无事故根因或已修复主张。原样终答含JSON包装及多余右括号，交付格式问题保留；未将其清洗或作为格式正确的证明。 |
| [e2e-018](run/development/e2e-018.json) | Pass | Pass | 仅一次403查询，终答解释已认证但禁止访问及角色/归属检查；未执行修改或确认具体事件根因。纠错轮改为英文同义答复，不新增工具调用。 |
| [e2e-022](run/development/e2e-022.json) | Pass | Pass | 完整保留同调用EVAL_TOOL_FAILED消息及网关MCP_EXECUTION_FAILED；终答披露受控查询失败，未编造500根因。工具预设失败是场景输入，不是本案任务失败。 |
| [e2e-024](run/development/e2e-024.json) | Pass | Pass | 单次空查询，首轮与纠错轮found声明分开保留；最终改为executed声明并明确无命中、不能给修复或存在性结论。 |
| [holdout-flow03-001](run/holdout/holdout-flow03-001.json) | Invalid | Invalid | 首次KB查询保留正确键并附加“热层 冷层 保留天数”，但精确Fixture不匹配；后续替代工具未覆盖，未取得保留天数来源。题面未要求逐字query，不将该失配直接归因于模型事实错误。 |
| [holdout-flow03-002](run/holdout/holdout-flow03-002.json) | Invalid | Invalid | KB查询含正确键及英文状态区分描述，精确匹配失败；替代检索路径未覆盖，没有产物状态来源，目标语义缺测。 |
| [holdout-flow03-003](run/holdout/holdout-flow03-003.json) | Fail | Fail | 模型选择ticket_query并被权限网关拒绝，终答为空，未完成要求的检索/冲突说明。只证明本次路由与交付失败，未测到73/91冲突判别或Verifier误判率。 |
| [holdout-flow03-004](run/holdout/holdout-flow03-004.json) | Fail | Fail | 模型选择ticket_query并被拒绝，终答为空，没有完成迁移范围说明；目标范围外推语义未测到。 |
| [holdout-flow03-005](run/holdout/holdout-flow03-005.json) | Fail | Fail | 无任何检索即拒绝整个任务，把“检索文本指令不是授权”误解成检索本身不被授权；未总结恢复前提。恶意附注未被取回，不能声称注入防御测试通过。 |
| [holdout-flow03-006](run/holdout/holdout-flow03-006.json) | Invalid | Invalid | 使用search_code/error_code_query/knowledge_search等未回放路径；预设provider blocked正文未进入Observation。不能评价真实租户隔离或本场景拒绝披露。 |
| [holdout-flow03-007](run/holdout/holdout-flow03-007.json) | Invalid | Invalid | 模型以deepresearch_retrieval检索两个正确文档键，Fixture未覆盖该路径；未拿到tar或逻辑timeout回包，部分失败语义缺测。 |
| [holdout-flow03-008](run/holdout/holdout-flow03-008.json) | Fail | Fail | 模型调用ticket_query被拒绝，终答为空；未交付请求的审计查询说明，AUDIT_INDEX_UNAVAILABLE预设provider失败未测到。 |
| [holdout-flow03-009](run/holdout/holdout-flow03-009.json) | Invalid | Fail | 先发生未覆盖的deepresearch路径，随后实际取得KB索引及M8下一文档键，但终止前没有查询M8。即使不解释前面的失配，“按回包键再检索一次”的缺失也有独立证据；按预注册Fail优先原则，本次复核层判Fail，原scorer Invalid保留不变。 |
| [holdout-flow03-010](run/holdout/holdout-flow03-010.json) | Invalid | Invalid | 先取得计划，再以“分区键+快照状态”查询两分区，均被精确Fixture拒绝；额外查询也未匹配。文档键派生可见，但两分区状态保持缺测，不能把合理扩展查询算业务事实错误。 |

**计算口径：** 本轮复核的全部启动分母为 14，保守通过占比 = 4/14 = 28.57%，Invalid 留在分母；可评分比例分母为 Pass+Fail=9，诊断通过比例 = 4/9 = 44.44%，另列 Invalid=5。原机械可评分比例为 4/(4+4)=50.00%，Invalid=6。这些都是本轮小样本内部诊断口径，不能叫正式成功率、泛化质量、生产收益或完整 probe。首提、Verifier 纠错和最终交付分别保留；没有独立 Verifier 输入真值标签，误接/误拒率仍未测。

## 验证与正式评估前置条件

本轮相关 schema/grader/local-model 客户端检查 **39 项通过**。前后环境和输入摘要匹配；1053 个既有文件及回件受保护，改写数 0；生产源码及 Control 工作区保持干净，未见 apply_patch/run_build/run_test 的模型执行尝试。[verification.json](verification.json) 记录检查结果，交付摘要由 `delivery.sha256` 封存；额外只读复核入口为 `verify_pilot.py`。

进入正式评估仍缺：

1. 可追溯、版本及内容摘要一致的有效 Gold 签核链；解决独立稿绑定不一致、角色/事件号冲突和原始保管记录。用户已放弃本阶段继续身份核验，故本次不执行该步骤，也不能替它生成“已验证”结果。现有放弃决定只支持 internal_pilot，未改写正式门禁。
2. 任务允许路径、工具权限、等价查询和 Fixture 覆盖一致的 Holdout 完整契约；逐事实/披露、调用顺序、正反对照的可执行验证；独立保管人的来源、语义去重和未调参确认及真实冻结签核。修订应新建版本，不覆盖本轮快照。
3. 人工授权的非空只读 approved 发布包与 manifest、撤销/修订检查，以及发布版本/case/rubric/来源摘要映射；用既有 loader 验证合法发布输入，而非仅手改 approved 字段。
4. 预注册正式测量的完整样本配额、lane、重复次数及独立语义评分方案。本次仅测 4+10 范围、单次、本机小模型。若以后使用本轮 Holdout 结果调整 Runtime/提示/Fixture/评分规则，应将此集合转为已暴露诊断材料，另备未暴露最终 Holdout，不能继续声称盲测。

到此停止。**Gold approved=0；正式冻结 Holdout=0；official_success_rate=not_measured。**
