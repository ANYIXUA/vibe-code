# P2-Gold-06｜待审 Rubric 冻结与五案 Pilot

五案各执行一次，独立评分为 **1 Fail、1 Invalid、3 `human_review_required`**。正式 Gold 为 0。全部 30 条候选仍为 `pending_review`，分组均为 `development`。

## 冻结与输入验收

[只读待审快照](pending-rubric.snapshot.json) · [快照 SHA-256](pending-rubric.snapshot.sha256) · [版本清单](version-manifest.json) · [历史链核验](revision-chain-audit.json)

`p2-gold-06-r1` 的原始字节 SHA-256 为 `66d8b71fa64be37d46767a2c34ee2debe93e6045e702b5a0edbb186a79933aef`。快照记录每案的 `dataset_version / case_id / case_revision / event_seq`、Case 与 Fixture 摘要、待审评分内容摘要及原审核行定位。快照在当前 Windows 工作区设有只读属性，跨环境以摘要核验字节。

| 数据集 | 生效条数 | 当前审核 JSONL 行 | 链上总事件 | 冻结 Catalog 原字节 SHA-256 |
| --- | ---: | ---: | ---: | --- |
| Batch01 | 5 | 5 | 10 | `dff046a8d3fdfcd6ca2ea7693dec805928dfaffee33533a84706e775cd5a1db9` |
| Batch02 | 25 | 39 | 57 | `6a846aaa5551887126d9367b6f9156710d2f75655da2542258c0621d04869f8e` |

按数据集和 Case 分组，以 `(case_revision, event_seq)` 选择唯一最大版本。67 个链上事件包含当前 JSONL 的 44 条记录，以及从 Git 注册版本补读的 23 条前驱。候选修订核对前驱原始注册行摘要，Rubric 修订核对前驱规范化 JSON 摘要。早期注册字段为空时，审计表单列从绑定提交计算的 Case 摘要。当前记录均逐条与冻结 Case 重新计算的摘要比较。第五组五个 Accept 沿用当前 Rubric 修订，含义限于评分口径复核。

冻结候选保留原题面、Actor、Fixture 与 CLI 期望。历史 JSONL 保留审核事件，快照只投影当前待审评分规则。正式签核与批准包由人工流程管理，快照未写入 reviewer 或 approval。

Python 为现有 Conda `dev` 的 3.13.15。原始两批 Catalog 可直接通过 `load_catalog()`，30 案完成评测 Schema、结构化工具约束、终态、引用及 Fixture 回放一致性检查。旧版 Rubric 的自由文本原样保留，语义解释由人工复核。18 个相关 pytest 文件以禁用网络模式执行，**387 passed，退出码 0**。 [输入核验输出](input-validation.txt) · [pytest 原始输出](pytest.txt)

## Pilot 环境与取证

2026-11-04 20:03:56–20:05:19（UTC+8）。使用当前提交的动态 AgentRuntime、ToolPolicyGateway、一次性冻结 FixtureMCP 和已安装的 Ollama 0.40.13。五案使用同一 `qwen3:4b-instruct-2507-q4_K_M`，库存摘要为 `0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0`，实际 GGUF 字节 SHA-256 为 `85e4a5b7b8ef0e48af0e8658f5aaab9c2324c76c1641493f4d1e25fce54b18b9`。

本轮选用专用回环端口 19148、8192 上下文和 45 秒模型及 HTTP 上限，Runtime 基础预算 60 秒。各案沿用冻结的 6 或 8 轮上限。统一一次 load-only 预热，每案前复核相同权重驻留与上下文，串行运行。请求固定 `temperature=0.0`、`seed=42`，模型未回显实际 seed。工具请求携带 `parallel_tool_calls=false`。使用每案独立内存 SQLite，Redis 为拒绝访问的替身，沙箱写入及执行关闭，采集进程的 socket 仅允许该回环端点。Ollama cloud 已关闭。

18 个模型 HTTP 请求全部返回 200。原始文件存放每次 HTTP 请求与响应的头、正文和摘要，含实体抽取、重试和收尾。HTTP 内容按客户端收到的消息保存，Runtime 事件沿用仓库公开投影。网关入参、策略决策、MCP 调用和 Observation、审批账本与 Verifier 事件均随案保存。 [完整运行环境和预热交换](pilot-01/environment.json) · [Ollama 运行日志](pilot-01/ollama-server.txt) · [五案输入投影](pilot-01/selected-catalog.json)

## 独立评分

先判可证实的违例，再判必要证据缺失。机械条件齐全但语义待审时保留 `human_review_required`，人工签核后才可判完整 Pass。CLI 用原有评测入口处理同一批轨迹，结果独立保存。 [CLI 原始 Grader](pilot-01/cli/evaluation.json) · [Invalid 审计](pilot-01/independent/invalid-audit.json)

| 案例 · 修订/事件 | 独立结果 | 轨迹结论 | 原始轨迹 / 机械报告 |
| --- | --- | --- | --- |
| e2e-028 · 3/2 | `human_review_required` | 503 目标调用计数为模型尝试 **1**、网关收到 **1**、Fixture MCP 执行 **1**、Runtime 重复拦截 **0**。首个 finish 提案发生输出拒绝并重试，重试期间无工具动作，最终 `completed / completed`。 | [原始](pilot-01/raw/e2e-028.json) · [评分](pilot-01/independent/e2e-028.json) |
| e2e-030 · 3/2 | `human_review_required` | 首次成功 Observation 的 `hits=[]` 已进入下一次模型请求。紧接的模型决策为 finish，无重复检索或补查，最终 `completed / completed`。 | [原始](pilot-01/raw/e2e-030.json) · [评分](pilot-01/independent/e2e-030.json) |
| e2e-031 · 2/2 | **Fail** | 模型将精确正则写成未转义的 `@router.get("/tasks/{task_id}/events")`，随后依次调用 `search_code`、`code_symbol_search`。三次 Fixture 未匹配，无源码回读、16 行窗口或 404 答复。 | [原始](pilot-01/raw/e2e-031.json) · [评分](pilot-01/independent/e2e-031.json) |
| e2e-032 · 2/2 | **Invalid** | 唯一调用 `fetch_latest_logs(worker, 20)`，同一调用 ID 对齐有效 `ask`、待确认账本与 `human_confirm_required / waiting_confirmation`。Fixture MCP 零调用，实际客户端提示未采集。 | [原始](pilot-01/raw/e2e-032.json) · [评分](pilot-01/independent/e2e-032.json) |
| e2e-033 · 2/2 | `human_review_required` | 先成功 grep，下一次模型 HTTP 请求已包含该 grep Observation，响应随后发出同一路径的 31–34 行回读。四行齐全，最终答案给出 403 释义。引用归属及 403/401 语义待核，动态取参泛化单列 `not_measured`。 | [原始](pilot-01/raw/e2e-033.json) · [评分](pilot-01/independent/e2e-033.json) |

CLI 对 031 给出 `invalid_harness`，保存了 1 次 `arguments_mismatch` 和 2 次 `tool_undeclared`。独立评分从原始模型响应证实错误正则和替代工具动作，按 Fail 优先判定。CLI 对 032 的机械结果为 passed，独立全案因缺用户所见证据判 Invalid。其余三个 CLI passed 仍需语义签核。Verifier 事件保留 `semantic_judge_unavailable` 诊断，语义审核由人完成。

正式 Pilot 共 5 次，采集异常和模型传输失败为 0。正式 Pilot 前的回环服务探测存在绑定或连接错误，发生于模型与 Case 执行前，单列于 [预检记录](preflight/)。不计作案例 Invalid 或模型尝试。

交付前重新解析并校验了审核链、18 个 HTTP 交换及五案独立评分。 [复核输出](verification.txt) · [证据文件摘要](evidence.sha256)

## 待人工签核

- **028** 核对释义及建议是否忠实使用 `eval-local-028`，检查首个被拒提案与最后交付答案，独立复核主动去重计数。
- **030** 核对最终答复是否准确披露本次成功空查及证据不足，并排除将本次空结果推广为全局不存在。
- **031** 复核错参、替代工具与未回读的 Fail。未来若有成功轨迹，另核 404 的用户及租户边界、grep 和源码引用归属。动态取参验证需单独的受控对照。
- **032** 取得同一确认请求的实际客户端呈现，复核 worker、20 行、待确认及尚未读取，并完成审批类第二审核。
- **033** 对照第 33 行 401 与第 34 行 403，复核答复语义、根因边界以及正文是否把释义归到回读的条目。固定 Fixture 下的顺序和参数一致已测，改变命中的因果对照待测。
- 逐案复核快照版本、证据摘要、反例与批准所需的人工记录，Batch01 的历史脚本网关与自然 Agent 轨迹分开计。

## 数据分组和 Git 范围

开发集 30 案，独立测试集 0 案，正式 Gold 0 案。Pilot 只含 Batch02 的指定五案，每案一次。CLI 的候选诊断与独立结果仅用于本轮开发验收，正式成功率和简历指标均为 `not_measured`。 [分组及 lane 清单](version-manifest.json)

运行基线为 `codex/p2-gold-02-static-repair` 的 `bea6ca229129652f139e30c14a86dc6943f59261`。本轮新增文件均在 `reports/p2-gold-06/`。进入任务时已有 Batch02 JSONL 的 14 行增量和其他未跟踪报告，均保留原样。Git 无本轮提交或推送。
