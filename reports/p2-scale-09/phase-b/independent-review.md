# P2-Scale-09B 独立代码审查（首次）

审查范围：`config.py` 的单一开关、Runtime 相对 `runtime-before.py.txt` 的差异、新增完成协议模块与测试，以及本目录设计计划。只读检查实现与必要调用方；唯一写入为本报告。未读取 Holdout、密钥或 `.env`，未进行在线调用，未改动生产代码、评分器、Fixture、Verifier 或数据集。

## 已确认的优点

- 开关默认 `False`，关闭时 `_completion_messages` 返回原消息，新增审计和披露均有开关保护。
- 静态协议在 ContextBuilder 前进入临时 system 投影，计入既有上下文预算；没有把 Observation 正文或动态证据 ID 提升到 system，也没有回写原消息历史。
- 未新增模型推理入口，未修改 Verifier 入参或终态条件；通过验证的正文没有被新增协议事后改写。现有工具选择和权限执行仍经过原路径。
- 测试覆盖了真实 Runtime 的多工具、失败、缺证据、Verifier 拒绝和审批分支；模型替身清楚限定为协议与状态测试。

## Critical

未发现。

## Important / P2（应在后续实验前修复）

### 1. 未验证候选正文新增进入公开事件和结果

位置：`app/services/codeagent_agent_runtime.py:557-560`；公开出口为同文件 `577-578`、`1562`。

新增 `completion_envelope.proposed_final_answer` 保存完整候选正文后，`model_decision` 事件立即携带它，此时尚未到 `614` 的 Verifier；`_dynamic_result` 又把它原样包含在 `decision_trace`。因此，即使候选被拒绝，原本没有进入公开答复的完整不实结论仍新增暴露到事件回放与结果 JSON 中。该问题没有把 Runtime 标为完成，但扩大了未经验证的答复正文的公开路径，不能用最终 `final_report` 已拒绝来证明没有暴露。

原始 HTTP 和私有 `pending_decision` 检查点已保存原候选。建议新增公开审计字段只记录候选 SHA-256，继续完整保留既有原始审计，不将候选全文复制到公开事件/结果。

必要回归：模型提出一段唯一的虚假执行候选并被 Verifier 拒绝；在消费全部 `model_decision` 等事件时，以及最终 `decision_trace` 中，都找不到候选全文，而私有原始决策/检查点仍完整保留；终态仍为失败，工具调用数不变。当前只检查 `final_report` 不含虚假执行文本的测试未覆盖此公开路径。

### 2. 已有 RAG 前缀阻止失败终态披露

位置：`app/services/codeagent_agent_runtime.py:1541-1542`；与同文件 `1619` 的调用顺序交互。

`_dynamic_terminal` 先执行 `_apply_rag_disclosure('', observations)`，再进入 `_dynamic_result`。只要历史工具结果包含 RAG degraded/unavailable/fail_closed 状态，这一步便使正文非空；新增 `if not final_answer` 分支随后跳过，最终只剩检索降级文案，遗漏实际超时、权限拒绝或验证失败的终态披露。

已通过离线 AST 抽取并直接执行上述真实方法复现，不导入应用或加载配置：`status='failed'`、`stop_reason='deadline_exceeded'`、原正文为空。没有 RAG 时得到“执行超时，尚未形成可验证的完整结论”；加入 unavailable/local_keyword Observation 后仅得到 `[检索降级] RAG 服务当前不可用…`，`empty_terminal_disclosure_added=False`。状态保持失败，但用户正文缺少本功能承诺的失败/未完成含义。

建议按 Runtime 原始正文是否为空决定添加保守披露，然后复用原 RAG 前缀逻辑，保持已接受答复和关闭分支不变。

必要回归：通过真实 `_dynamic_terminal` 或 Runtime 路径测试 RAG unavailable/degraded/fail_closed 与 timeout/permission_denied/verifier 失败组合；同时断言 RAG 披露和对应终态披露、原 `status/stop_reason`、无额外模型/工具调用。当前直接调用 `_dynamic_result` 且观察为空的参数测试绕过了该交互。

## 验证与测试边界

- 本次独立审查执行了静态差异核对与无文件副作用的离线方法复现；没有重跑完整 pytest。
- 读取到的既有 `phase-b/green.log` 记录 `test_real_waiting_confirmation_does_not_execute_or_complete` 因 confirmation secret 为空失败，因此该旧日志不是绿色验证证据。调用方应在修复后保存新日志；这不被归因于协议生产逻辑。
- 建议针对强制 finish-only 收尾再断言协议仍在 system、传给模型的工具列表为空、原消息/Observation 不变；这些是关键接入性质，不应只通过最终正文猜测。
- 静态提示不能证明实际模型遵从、来源语义正确或不受注入影响。它也会出现在可选择工具的普通轮，可能间接改变模型选择和在线终态；已确认的是 Runtime 状态机和授权门禁没有被新增代码绕过，并非同一任务在线状态必然相同。

## 未作判断的范围

- Holdout、正式 Gold 状态与线上改善幅度：本任务明确禁止读取或运行，不能从离线替身推断。
- 工作区其他既有差异：不属于本次实现，不作归因。
- 既有 Verifier/工具权限/评分器本身的完整可靠性：本次只检查接入没有绕过或改动它们，未进行扩大安全审计。
- 全量 pytest 的后续结果与 Windows 子进程问题：执行由主任务负责，本报告不把未完成运行当作通过。

## 结论

**With fixes。** 核心变更保持了默认关闭、临时上下文和原门禁边界；上述两项应先修复并补充对应回归，再冻结代码进行在线实验。本报告是首次审查，修复后的差异与新验证结果需要再次核对。

---

## 定向复审结论（修复后追加）

本节追加复审结果，以上首次审查记录保持原样。复审范围仍为指定生产差异、协议模块及其离线测试，不涉及线上实验、Holdout 或其他既有工作区变化。

### 首次两项 Important 均已关闭

1. **公开候选正文：已修复。** `codeagent_agent_runtime.py:557-561` 现在只添加 `proposed_final_answer_sha256`，没有把候选正文复制到公开决策记录；原 `asdict(decision)` 检查点保存路径保持完整。新增测试检查全部事件载荷中不存在唯一候选全文，且私有检查点仍保存同一原文，最终仍被拒绝。这覆盖了首次仅检查 `final_report` 的缺口。
2. **RAG 前缀吞掉失败披露：已修复。** 开启时 `1543-1546` 先按 Runtime 原始正文补终态披露，再沿用既有 RAG 披露；`_dynamic_terminal` 的关闭分支仍按原顺序执行。新增 3 种 RAG 情况 × 3 种失败终态的 9 条回归验证两类披露同时存在、状态与停止原因不变。未新增模型调用或改变 Verifier 入参。

### 复审发现的 Minor 已同时修复

移动 RAG 处理后，曾以最终正文差异计算 `empty_terminal_disclosure_added`，使“已有非空失败正文只增加 RAG 前缀”被误记为添加空终态披露。当前 `1542-1545` 单独记录 `terminal_disclosure` 是否真正产生正文，`1552` 使用该布尔；新增对应测试保留原有失败正文并断言标记为 false。`audit-label-red.log` 记录修复前 1 failed；该项已关闭。

### 验证证据与限制

- 独立运行新增首批 10 条回归，开启黄金离线网络阻断、使用明确测试配置、关闭字节码和 pytest 缓存：**10 passed, 26 deselected，退出码 0**。未在线调用，也未加载真实凭据。
- 已核对主任务最终 `green-verified.log`：**36 passed in 3.94s**。这是主任务保存的完整文件测试证据；独立执行的结果仅为上述 10 条，不混称独立跑过全部 36 条。
- `review-red.log` 的 10 failed 与原两项问题一致；新增 3 条历史原始响应回归分别确认截断/缺字段 finish 仍被原解析器拒绝、注入引用声明仍被原声明校验拒绝。它们作为离线边界回归有意义，不能证明新的线上改善。
- 本次修复未扩展静态协议内容，唯一设置仍默认 false；原授权、工具执行、Verifier 和终态分支没有被改写。提示可见于普通决策轮及模型遵从性等首次记录的机制限制仍成立。

### 最终审查判断

**本次指定代码范围可继续冻结及受控实验；无未关闭的 Critical / Important。** 两项首次问题及后续审计标记问题均已有对应修复和回归证据。本结论仅是代码审查与离线边界验证，不代表全量 pytest 已通过、模型语义质量已验证或正式 Gold/线上结果已获批准。
