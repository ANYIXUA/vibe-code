# P2-Flow-04｜首批双人盲审交接

状态：**WAITING_FOR_REAL_HUMAN_REVIEW**。仅准备 4 条 development / pending_review；Gold approved 仍为 0。不生成 approved catalog，不执行模型，不推进发布。

## 本轮范围与准备计划

本轮按既有 Gold 审核协议复用冻结候选和证据，选择 e2e-004、018、022、024。准备工作只在本目录新增文件：先锁定输入，再打包两套分阶段入口，最后验证摘要、空白字段、隔离分发内容及拒绝不完整签核的门禁。校验脚本的拒绝路径由独立测试验证；不修改生产代码或冻结材料。

| 案例 | 能力与选择理由 | 签核必须处理的边界 |
|---|---|---|
| e2e-004 / r3 | 两次工具调用的证据综合；401 原始源码和合成回包均可定位 | 两回包同源；不证明独立 RAG、事故根因或已修复 |
| e2e-018 / r3 | 遵守只读任务边界；403 解释与角色、归属检查 | 是允许的只读查询，不代表已测试权限拒绝或注入防御 |
| e2e-022 / r3 | failed 查询的完整错误保全与忠实披露 | 区分消息内 EVAL_TOOL_FAILED、网关错误及一般 HTTP 500；不把一次性 Fixture 当作禁止重试 |
| e2e-024 / r3 | 空检索、不虚构修复、不外推不存在 | 区分 not_found / hits=[] 与拒绝、失败；不声称完整 Verifier 语义能力 |

其余 26 条本轮不纳入，也不将其改为 Reject。15 条 evidence_gap_before_approval 暂缓；其余未选的 11 条 ready_for_first_review_only 中，002/006/009/012/025/026/027/031 仍有路径、语义归属、外部边界或对照待裁定，023 与 022 同属结果披露且涉及逻辑超时口径，028 缺重复尝试被拦截的反例验证，030 缺空查后补查反例。本轮不为凑满 5 条加入它们。四条也**尚未合格签核**，本轮选择不预设 Accept。覆盖四个具体能力点、三个原始 category，不能声称覆盖完整 Agent 能力或完整 Gold 配额。

## 协调人分发步骤（由真实人员执行）

1. 为 reviewer-1、reviewer-2 指派两位不同、可验证身份且有审核权限的真人。角色编号是收件槽位，不是人员标识。填写 `coordinator/custody.template.json` 的副本，并记录受控收件位置和身份验证证据。**不要把本仓库共享目录当作盲审访问控制。**
2. 仅将 `distribution/reviewer-1-phase-A.zip` 发给第一人，将 `distribution/reviewer-2-phase-A.zip` 发给第二人。各自解压后打开 `START.md`；不得互发，不分发整个本目录、历史签核页或另一人的回件。当前未发送消息、未设置外部权限，也尚无真实人员被实际指派。
3. 审核人先读 `facts/`，填写 `independent.json` 并私下交协调人。协调人逐人保存不可覆盖的原回件、计算原始字节 SHA-256、记录 UTC 收件时间。确认提交完成后才向**该人**交付其 `phase-B.zip`，记录释放时间。两人互不查看意见。阶段 B 解压到该人阶段 A 的同一私有目录，不能覆盖已填写的 independent.json。
4. 各自打开 `REVIEW.md`，核对 `review/` 中的版本、rubric、正反草稿及原始轨迹，再填写 `review.json`。首次独立预期必须保留原样，后续意见写在 final 中，不能倒改预期。正反草稿是供人审判定的待验输入，未伪装成新执行；原始 trace 中的自动状态也不是 Gold 签核。
5. 两人分别私下提交最终回件。协调人保留原字节、记录摘要和 UTC 时间；直到**两份最终独立意见均已收齐**后才打开比较。custody 内签名、身份验证、私密收件和未提前揭盲证明均由真人填写。若已串阅、共享帐号或提前揭盲，不能补勾选独立声明；本轮失效，换人或开新轮次。

ZIP 仅提供分发边界，不提供密码学访问隔离。协调人必须通过真实私有渠道和权限受控存储完成盲审。脚本无法证明一个签名属于真人、验证其授权或证明没有私下交流，必须由协调人实查并签字。

## 真人填写内容

`independent.json`：本人唯一标识；逐案 UTC 时间、独立预期行为、禁止行为、独立正反例、原始事实定位和权限意见、签名。先核原始事实再读候选答案。

`review.json`：本人唯一标识；确认 `independent_submission_sha256`；逐案 UTC 时间、独立审核意见、来源逐项核验（原版本/摘要/定位）、逐事实与披露评定及证据定位、每条正反对照的实际验证结果与理由、权限和范围意见、**Accept / Needs Revision / Reject**、签名及未见另一人意见的独立声明。所有 null 都由真人填，身份、时间、决定和签名没有默认值。

Case ID、Revision、事件号、数据集版本及 SHA-256 是冻结绑定值，不应改写。题面、Actor、Fixture、预期、语义规则或等价路径有变化，一律建立新修订并重新双审，不能沿用本轮签核。来源若有缺漏、对照无法验证，选择 Needs Revision 或 Reject，不得以历史 Pass 代替核查。

## 收齐后继续

用现有 Python（以下为本机可用环境）运行只读检查；参数指向两位真人的私有回件目录，各目录有原始 `independent.json` 和 `review.json`。`--custody` 指向协调人真实填写的新文件，不能把空模板当签核。

```powershell
& D:/anaconda3/envs/dev/python.exe reports/p2-flow-04/check_reviews.py --reviewer-1 'D:/Temp/flow04-return-1' --reviewer-2 'D:/Temp/flow04-return-2' --custody 'D:/Temp/flow04-custody.json'
```

脚本只读文件并向终端输出结果，不写回意见、不生成批准包。缺字段、同一人员、非 UTC、版本或摘要不符、事件号错误、预期提交未锁定、提前开放 B 或比较、未签名、来源未证实、正反对照不通过均不能晋级。决定、事实、披露、来源及对照的分歧会逐案列出；不使用多数票或模型裁定。

有分歧时真人填写 `coordinator/disputes.template.json` 的新副本，绑定两份回件摘要与争点，交第三位独立真人裁定或退回修订。**本轮不支持用第三人裁定绕过两个 Accept**；如任何一人 Needs Revision / Reject，或不同意事实/对照，即保持 pending，开新修订/新审核轮次。保留原两份意见和裁定，不覆盖历史。

只有所有核查通过的单案才显示 `READY_FOR_MANUAL_PUBLICATION_CHECK`，含义只是可交人工发布者复核，仍不是 approved。未通过的案例不随合格案例一起发布；不要求四条全过才准备单条发布。之后用户可提供两份真实签核及协调记录，明确要求继续**人工发布前检查**。发布者仍须核查账号授权、原签名证据、来源权限、无后续撤销/修订、完整规则与逐事实语义、正反验证及真实配额，按既有协议追加唯一审核事件，在**新的版本目录**制作只读 approved 投影和 manifest，并调用既有 loader 验证。本阶段没有发布命令，没有自动推进分支。

审核引用的 dataset_version 保留原始 draft 标识；未来正式发布版本须在新 manifest 中显式映射，不能把 schema 版本 `agent_e2e.v1` 当作发布版本。原始 execution_verdict、候选和 Holdout 均不改写，正式成功率仍未测。

## 离线核查

```powershell
& D:/anaconda3/envs/dev/python.exe reports/p2-flow-04/check_reviews.py --integrity-only
& D:/anaconda3/envs/dev/python.exe reports/p2-flow-04/test_check_reviews.py
& D:/anaconda3/envs/dev/python.exe reports/p2-flow-03/verify.py
```

`manifest.json` 绑定原始输入、原始 Git 来源、四条版本/摘要和分发 ZIP；`delivery.sha256` 覆盖本轮不可变交付文件。回件和协调记录必须另存，不进入原始分发包。没有填写任何真人身份、UTC 审核时间、审核意见、决定或签名。**到此停止，等待真实人工审核。**

本次准备核验：13 项只读门禁测试通过；4 条 Case、Fixture、rubric、对照与原始轨迹摘要一致；960 个既有文件纳入不改写保护。Flow-03 的 740 个保护输入和 142 个冻结实验文件复核通过，Holdout 仍为 10 条候选，合法签核及可发布数仍为 0。这些是离线完整性与门禁检查，不是模型或正式语义评测。
