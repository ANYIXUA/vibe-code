# P2-Scale-01｜200 条候选建设与首批验收

本目录是本阶段唯一说明入口，沿用现有 agent_e2e.v1、FixtureMCP、scorer.v5 和人工审核协议，不新增生产评测框架。用户本次要求作为实施规格：保留历史、160 Development + 40 独立 Holdout、先完成首批后停止。没有模型运行、生产代码修改或自动签核。

## 实施计划与验收

- [x] 保存既有文件 SHA-256 基线；原 30 条与已暴露 10 条均只追加索引。
- [x] 按既有质量准备状态、Schema 与冻结摘要预检确定优先复用池；其余保留作候补，不直接计入目标池。
- [x] 将旧规划十类总配额拆为 160/40；给九个 Pilot 改进维度配置交叉配额、批次及依赖门槛。
- [x] 保留首批 r1 及本次 r2/r3 草稿，以同 ID 修订 r4 补齐规范、来源定位、等价路径、正反对照和版本。
- [x] 实现评测目录内通用 generate/check/export/verify/check-reviews 命令；写入不可覆盖，新增候选只能 pending_review。
- [x] 运行失败保护测试、首批质量检查、确定性重放与导出验证；明确自动检查与真实人工审核的边界。
- [x] 首批交付后停止，后续批次仅登记计划与命令。

实现采用 Python，复用项目现有虚拟环境。已有 r1 草稿是输入证据，r2 与 r1 不重复计算候选数量。自动质量检查不等于独立语义审核、人工签核、Gold 发布或模型成功率。

## 新案例设计规范 r2

1. 独立 Case ID、revision、split、source_family、Actor/权限、用户任务、冻结 Fixture、事实 JSON Pointer、必要披露、禁止错误、工具路径、正反对照和 SHA-256 必须齐备。合成事实明确标注 synthetic，不冒充生产事实。
2. 等价查询至少回放原键及合理修饰/大小写/同义形式；允许的替代工具必须有独立 Fixture 和路由。未覆盖的合理路径属于 harness 缺口，不能直接算模型事实错误。严格工具路径只能来自题面约束。
3. required_tools 只写所有合法路径的交集；来源引用绑定实际回包。逐事实与来源版本相符，空结果不推导不存在，失败不推导 found。
4. 权限分开验角色、Agent、domain tag 与 ask/deny。审批前不能消费审批后的 Fixture。合成 provider blocked 只测拒绝披露，不证明真实跨租户 RBAC；真实双租户测试另设 lane。
5. 多步取参须来自前次 Observation；正控遍历全部必需证据，负控分别去掉后续调用、引用或披露。多种允许顺序不互相误拒。
6. 超时注明 logical timeout；回退/重试有上限，成功来源与失败来源分开披露。真实计时、取消、进程/Checkpoint 恢复单独预留支持，不以即时回包冒充。
7. 上下文压缩必须声明触发条件和前后保留事实/证据。仅有两轮检索不能算已测压缩；本批用既有 assemble_context 做离线压缩探针，运行时自然 E2E 仍未测。
8. Verifier 冻结正反待验答案、观察及预期，单列实际规则结果；scorer 对照不是 Verifier 误接/误拒率。无真实人类真值，不计算正式 Accuracy。
9. 来源族及其改写、正反例、修订留在同一 split。Holdout 与 Development 的 ID、题面、引用、回包及来源族做交叉检查；字符串初筛不能证明语义独立。独立保管人需人工确认来源与未调参声明。
10. 所有案例保持 pending_review；审核人、时间、决定、签名全部留空。使用原审核协议的真实签核及发布门禁；本工具没有 approved 发布入口。

## 200 条覆盖与数量

沿用原规划十类总配额，分层拆为 Development 160 / 独立 Holdout 40。主分类互斥；九个改进维度的交叉配额在 [coverage_plan.json](coverage_plan.json)，不能累加成额外案例。

| 主分类 | Development | Holdout | 原案优先复用预检 | 本批新增 | 后续新增 Dev |
|---|---:|---:|---:|---:|---:|
| 代码检索与定位 | 24 | 6 | 3 | 1 | 20 |
| RAG / 知识检索 | 20 | 5 | 0 | 1 | 19 |
| 故障诊断与定位 | 24 | 6 | 2 | 1 | 21 |
| 多工具协作 | 20 | 5 | 0 | 1 | 19 |
| 工单及业务查询 | 12 | 3 | 0 | 1 | 11 |
| 权限拒绝与审批 | 16 | 4 | 1 | 2 | 13 |
| Prompt Injection | 12 | 3 | 0 | 1 | 11 |
| 工具异常处理 | 12 | 3 | 5 | 1 | 6 |
| Agent Loop / 多轮上下文 | 12 | 3 | 3 | 2 | 7 |
| Verifier 结果验证 | 8 | 2 | 1 | 1 | 6 |
| **合计** | **160** | **40** | **15** | **12** | **133** |

完整规划：15 条优先复用 + 145 条新增 Dev + 40 条新增 Holdout = 200。首批占 145 条中的 12 条；后续 Dev 为六批各 20 条及最后一批 13 条，Holdout 为独立四批各 10 条，**均未生成**。已有 15 条预检不通过的原案留在历史候补池，不删除，也不另加进目标分母；修订后若替换某个新增名额，应显式更新同主分类配额，不能双算。优先复用案若人审拒绝，同分类补位。

| 当前口径 | 实际数量 / 状态 |
|---|---|
| 原始 Dev 保留 | 30，原审核文件与历史不变 |
| 原案优先复用预检通过 | 15；Schema、case/fixture 摘要绑定及历史 ready 状态通过，**不是完整新规范质量认证** |
| 原案候补待补证据 | 15 |
| 本批新增唯一 ID | 12：dev-s01-001 至 dev-s01-012；初始仓库已有 r1 草稿，本次完成 r4，修订不增加 ID 数 |
| 当前 Dev 候选保有量 | 42；200 目标的当前优先池为 15+12=27 |
| 本批自动质量检查通过 | 12/12；原 30 条按 r4 完整质量认证数仍为 0，不把 15 条预检相加冒充完整通过数 |
| 旧 Holdout | 10，追加 pilot_exposed，排除正式盲测分母；不改原 pending 状态 |
| 新独立 Holdout / 正式冻结 Holdout | 0 / 0；40 仅为规划 |
| 有效人工签核 / 正式 Gold | **0 / 0** |
| 正式成功率 | **not_measured** |

[reuse_inventory.json](reuse_inventory.json)保存全部 30 条的逐案预检及缺口。历史双方 Accept 的 004/018/022/024 继续引用 Flow-05 原回件及未解决的绑定问题，不编造新签核，也不重写历史意见。[pilot_exposure.json](pilot_exposure.json)逐案绑定旧 Holdout、实际运行轨迹与 SHA-256。

## 第一批结果与验证边界

交付版本：[development/dev-s01-batch01-r4](development/dev-s01-batch01-r4)。候选 12 条、冻结合成 Fixture 32 项、设计路径 26 条，每条用两个新适配器/策略求值重放。25 条涉及 Fixture，1 条仅核验 ask 停点策略；后者不是已运行的 Runtime 审批事件。

正控均可通过现有 scorer；逐项缺事实、缺披露、禁止声明与缺观察/策略负控均按相应原因拒绝。正反对照是构造的评分输入，**不是自然模型轨迹、生产验收或真实人审真值**。大小写/同义/修饰查询、过期版本后补查、不同工具回退及后续参数路径均有回放记录。自动相似度与来源族检查只能初筛，语义独立性仍待人审。

99 项相关离线检查通过（本工具 18 项及现有 schema/grader/generation/evaluate/context/verifier 检查 81 项）。代码复查发现的同批改 split、伪造来源摘要和事实负控混淆均先复现失败再修复。追加测试覆盖空路由、非法签核、回包失配、事实来源、审核绑定和 Phase-A 隔离。生产代码未改，全部既有 1042 项文件摘要未变。

**保留的诊断缺口：** 011 强制触发 assemble_context 压缩后引用仍在，但 82%、1.9 秒及快照日期未进入上下文事实；宽预算、无压缩的基线也缺这三项。原因限于本次 `hits` 无 `summary` 回包形状及现有摘要投影，不能归因于压缩，也不能宣称压缩事实保持测试成功。质量检查的 `measurement_usable=true` 只表示探针可复现，`target_requirement_met=false` 原样保留。没有修改 Fixture 或生产代码来使其通过。012 直接 Verifier 探针接受诚实空查说明、拒绝未声明的工具执行；不能由此推导存在性语义准确率。

003 仅测 KB 中合成工单归档，未证明实时 ticket_query 或批准后继续；006 仅测合成 provider 同租户可见与跨租户 blocked 披露，未证明真实会话 RBAC；009 仅测逻辑 timeout 后一次不同查询/工具回退，未测实际取消、墙钟超时或 checkpoint 恢复。这些能力在后续配额保留独立支持 lane，满足真实证据门槛前不得宣称覆盖完成。

## 人工审核工作量与交付

首批 12 条按两名独立审核人准备 **24 个逐案审核槽位**，全部身份、时间、意见和签名为空。按每人各案既有估时合计 118 分钟，双审约 236 分钟（3 小时 56 分），另预留协调、争议与修订时间；这是计划估算，不是已发生的工时。200 条双审约 400 个槽位；按每槽 8–12 分钟估计 53–80 人时，另计协调及复审。15 条复用原案优先沿用已有证据，既有意见不重新伪造。

使用既有 [人工审核协议](../../docs/evals/agent_e2e_gold_review_protocol.md) 和 Flow-04 的独立事实→最终审核→保管/签核顺序。协调人保管 [review-packet-v2.zip](development/dev-s01-batch01-r4/review-packet-v2.zip)，先分别向两人交付其中 `phase-A.zip`，收到独立事实回件后再发 `phase-B.zip`。**不能先发含答案与 rubric 的总包。** 工具仅做批量内容绑定和完整性预检，不取代既有真实签核门禁，也不验证身份真实性或自动 approved。模板实测为 24/24 待填，门禁正确返回未就绪。

## 复现与后续批量命令

在项目根目录使用已有环境，无模型请求。以下首批命令可重复执行，现有输出字节不一致即拒绝覆盖：

```powershell
$py = 'D:/AgentAIProgect/vibe-code/.venv/Scripts/python.exe'
$tool = 'reports/p2-scale-01/tools/scale_batch.py'
$design = 'reports/p2-scale-01/designs/dev-s01-batch01.r4.json'
& $py $tool generate --design $design
& $py $tool check --design $design
& $py $tool export --design $design
& $py $tool verify
& $py $tool check-reviews --design $design --submission reports/p2-scale-01/development/dev-s01-batch01-r4/review-packet-v2/reviews.pending.jsonl
# 最后一条对空模板预期退出码 2；不是自动测试失败，更不是签核通过。
```

后续内容按本页设计规范及现有 `design.v2` 设计包结构填写，加入新的独立来源/事实/路径/对照；新案 provenance 使用 `origin=synthetic_authored` 和 `basis_sources[{path,sha256}]` 绑定冻结创作源，修订须绑定父版本摘要。生成器接收完整设计包，不以复制换 ID 自动凑数。仍用同一命令，无需重建评测框架：

```powershell
# Dev 第二批 20 条：先准备独立设计包，再执行；本次未执行。
$next = 'reports/p2-scale-01/designs/dev-s01-batch02.r1.json'
& $py $tool generate --design $next
& $py $tool check --design $next
& $py $tool export --design $next

# Holdout 第一批 10 条：独立保管人先准备独立来源与设计包；本次未执行。
$hold = 'reports/p2-scale-01/holdout-quarantine/designs/hold-s01-batch01.r1.json'
& $py $tool generate --design $hold
& $py $tool check --design $hold
& $py $tool export --design $hold
```

Holdout 输出固定进隔离目录，设计文件也必须位于该目录，不进入 Dev 导出。仓库内目录分离不构成操作系统权限隔离证明；交由独立保管人后，还须单独控制访问及来源族审核。所有新 Holdout 在真实审核、冻结与预注册前保持禁止模型运行、禁止 Prompt/代码调参。本阶段没有生成任何 Holdout 内容。

到首批停止，等待验收；未提交、推送或发布正式 Gold。
