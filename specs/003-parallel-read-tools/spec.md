# CodeAgent 安全只读工具并行执行规格 v1

> 状态：待实施（Spec 已确认，不代表代码已改动或测试已通过）。
> 范围：vibe-code 的 `dynamic-agent-v1`，不是跨任务 Worker 并发，也不是多 Agent 协作。

## 业务目标

当前 AgentRuntime 每轮只处理一个工具调用；即使需要独立检索多个来源，也需要多轮模型决策。第一版允许**同一轮模型决策中最多 2 个独立、低风险的只读工具**同时执行，减少不必要的模型往返和等待时间。保持原有 ToolPolicyGateway、ToolCallLedger、Checkpoint、预算、MCP、Verifier 和审计约束。功能默认关闭，可随时回退串行。

## 用户场景与验收标准

| 编号 | 场景 | 可观测验收条件 |
| --- | --- | --- |
| FR-01 | Agent 同时检索代码与文档 | 模型可提交至多 2 个独立工具；经校验后，真实执行区间存在重叠，两个结果都返回同一轮模型上下文。 |
| FR-02 | 单工具和旧会话 | 既有 `tool_call`、单工具原生响应、旧 Checkpoint 均按原流程处理；功能关闭时表现与主分支串行模式一致。 |
| FR-03 | 安全白名单 | 仅可选的 `search_code`、`code_symbol_search`、`api_doc_search`、`knowledge_search`、`coding_standard_search`、`error_code_query`（实施前逐个核实无副作用、权限及运行环境）。未知工具默认不可并行。 |
| FR-04 | 不安全组合 | 包含写文件、`apply_patch`、`run_test`、`run_build`、SQL、Bash、外部 Web、需要人工确认或非白名单 MCP 工具的批次，不得并行执行；按明确错误/协议纠正或安全串行路径处理，不得静默放行。 |
| FR-05 | 权限与租户隔离 | 每个调用分别经过 ToolPolicyGateway 的身份、权限、参数、预算和 MCP 边界；并行资格不是执行授权。任何拒绝均不能实际执行对应工具。 |
| FR-06 | 调用账本与结果 | 每个调用有唯一模型 ToolCall ID、稳定账本 ID、独立状态/审计记录；结果按请求顺序与各自 ID 配对，成功和失败互不冒充。 |
| FR-07 | 故障恢复 | Worker 中断、工具超时、部分完成后重启：已完成结果可从账本恢复，不重复执行；状态不确定的调用沿用对账/人工复核，不直接重发；Checkpoint 可恢复批次进度。 |
| FR-08 | 完成判定与预算 | 批次产生的 Observation 按现有可信边界进入 ContextBuilder 和 Verifier；失败不得被隐瞒；单任务轮次、时间、Token、费用预算继续生效。 |
| FR-09 | 并发控制 | 每个任务最多同时执行 2 个合格工具；数据库 Session/事务不得跨线程共享，工具执行期间不得持有不必要的任务行锁；取消后停止派发新工具。 |
| FR-10 | 开关与对照 | 默认关闭，可通过配置关闭并回退；同一任务集对照串行模式与并行模式，披露成功率、模型调用轮数、P50/P95 耗时、失败率和重复副作用次数。 |

## 第一版边界

- **默认禁止并行**，只有白名单且经过策略验证的独立只读工具才允许；低风险等级、工具描述中的“只读”或模型自述都不足以授权并行。
- 单轮最多 **2 个**；不做提前执行：**模型流式响应完整结束，所有 ToolCall 参数解析与策略检查完成后**才调度工具。
- 不启用写操作/Bash/SQL/文件修改/测试/构建/外部 Web 并行；不改变 Worker 数量、任务队列和子 Agent 架构。
- 不因并发重构绕过工具账本、执行意图、Checkpoint、人工确认、资源预算、审计及 Verifier。
- 工具执行异常转为对应调用的失败 Observation，但不伪造其他调用成功；批次只能在所有调用都有确定结果或进入可恢复停顿后推进。

## 第一版成功条件

合格的双查询任务确实并发，模型能够引用两条独立证据；单工具任务与旧快照回放保持兼容；所有权限拒绝、工具失败、Worker 中断及恢复测试通过；不允许重复有副作用工具调用或丢失结果。性能收益需在可复现对照任务上测量，不预设提升比例，不以一条 Demo 代替成功率验证。

## 实现依据（截至 2026-11-25）

- `app/services/model_gateway.py` 和 `app/services/model_streaming.py` 当前设置 `parallel_tool_calls=False`；模型解析要求每轮恰好一个原生工具调用。
- `app/services/codeagent_agent_runtime.py` 当前使用单个 `decision.tool_call`，通过 `gateway.execute(ToolCallRequest(...))` 执行并持久化。
- `app/services/codeagent_tool_gateway.py` 使用数据库任务锁、ToolCallLedger、权限与预算治理；并行实现不得复用同一 SQLAlchemy Session。
- 参考独立学习项目的 Tool 并发安全声明、限流和批量调度思想；不照搬其提前执行或队列顺序实现。
