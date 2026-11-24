# 安全只读工具并行执行实施方案

> 状态：设计阶段；实施前以本地最新代码与当前分支核对。优先保留既有单工具路径，并用功能开关隔离并行增量。

## 一、当前调用链与改造点

现有：`ModelGateway.chat_with_tools()/stream_chat_with_tools()` → 单个 `ModelAgentDecision.tool_call` → `AgentRuntime` → `ToolPolicyGateway.execute()` → 单个 Observation/Checkpoint → 继续模型轮次。

目标：

```text
模型完整返回（可为 1~2 个 ToolCall）
  → ModelGateway 解析并验证唯一 ID、合法参数、批次大小
  → AgentRuntime 检查并行资格（白名单 + 真实权限/风险/确认策略）
  → 持久化批次决策和每个待执行意图
  → 有界并行调度器（每个工具独立 DB Session / 事务）
  → 每个调用独立 ToolCallLedger + 审计 + Observation
  → 协调器汇总并保存批次 Checkpoint
  → 按原顺序回填完整的 assistant tool_calls / tool messages
  → 下一轮模型 / Verifier
```

## 二、分阶段实现

### P1. 工具并行资格

在工具元数据/策略层定义独立的 `is_parallel_read_safe(tool_name, arguments, context)` 等价判断；默认 False。初始候选：`search_code`、`code_symbol_search`、`api_doc_search`、`knowledge_search`、`coding_standard_search`、`error_code_query`。实施时逐个核对真实 MCP Handler：是否触碰沙箱或共享状态、是否有写入/外部请求、是否要求确认。只有核实合格的工具才进入最终白名单，未核实的暂不开放。可读不等于可免权检。

预计涉及：`app/services/codeagent_tools.py`、`app/services/codeagent_mcp_tools.py`、必要的策略模块。

### P2. 模型协议兼容

扩展 `ModelAgentDecision` 的内部表示，兼容旧 `tool_call` 和新批次 `tool_calls`；原生 OpenAI 兼容响应最多 2 个，严格检查唯一 ID、函数名、参数 JSON 与输出边界。仅在开启开关且 Provider 支持时请求 `parallel_tool_calls=True`；不支持时保留单工具模式。结构化 JSON 决策保留原有单工具协议，是否扩展多工具需测试后决定。禁止将纯文本、未解析的流片段当作授权工具执行。

预计涉及：`app/services/model_gateway.py`、`app/services/model_streaming.py`、模型协议测试。

### P3. 调度器与执行隔离

新增有界调度器（名称可定为 `ParallelReadToolExecutor`），默认并发 2。现有 ToolPolicyGateway 为同步接口，可用有界线程池包装，但每个并行工作单元必须由 Session Factory 创建**独立**的 Gateway/Session；不得跨线程共享 SQLAlchemy Session、可变 Runtime 状态或 Checkpoint 列表。执行前分别做权限、参数与预算判定；每个调用使用独立账本 ID，结果在协调器侧按模型请求顺序汇总。

特别检查 `ToolPolicyGateway` 的任务行锁及事务边界：要确保提交意图后释放锁，再进入可能阻塞的 MCP 阶段；否则即便使用线程池也可能被数据库锁串行化。必须保持现有任务身份、租约/claim 和预算原子性。

### P4. Checkpoint、工具结果与恢复

原先一个 `pending_decision` / `pending_ledger_call_id` 的假设需要升级为向后兼容的批次状态（如 batch_id、ordered_calls、per-call status/ledger ID、next_turn、phase）。优先复用现有 JSON 快照字段；若需要改表，则单独提供迁移与旧数据兼容测试。

- 持久化 `model_decided` 的批次计划；每个工具开始前可追溯意图和账本关联。
- 每个工具结果与账本状态在各自事务中落库，再由单一协调器保存汇总进度，避免并发写同一 Checkpoint。
- 已成功或确定失败的调用，重启时读取账本结果，不重做；`executing/outcome_unknown` 按现有恢复/对账流程处理，绝不盲目重放。
- 一条失败不覆盖另一条成功。需要人工确认的工具不进入批次；旧版单工具快照继续恢复。
- 批量 ToolCall 在模型消息里保持完整且一一匹配，引用证据由现有 Verifier 核对。
- 取消/超时后停止新增派发，已发出调用必须按现有状态机确定或保留未知结果。

预计涉及：`app/services/codeagent_agent_runtime.py`、`app/services/codeagent_execution_store.py`、`app/services/codeagent_tool_call_store.py`、ContextBuilder/Verifier 相关协议测试。

### P5. 配置、回归与验收

建议新增配置（准确命名和 Settings 挂载位置以代码为准）：

```env
CODEAGENT_PARALLEL_READ_TOOLS_ENABLED=false
CODEAGENT_PARALLEL_READ_TOOLS_MAX=2
```

特性默认关闭。对测试替身使用异步屏障/事件证明实际执行区间重叠，不只比较耗时；检查日志、Call Ledger、Checkpoint 的完整性，覆盖故障重启和跨租户隔离。上线前比对相同任务集的串行与并行结果，确认成功率与可靠性不回退，再按环境灰度开启。

## 三、测试建议

- 协议：0/1/2/3 个工具，重复 ID，畸形参数，非白名单，Provider 不支持批量响应。
- 调度：两个独立只读查询确实重叠；只执行一次；返回乱序但回填顺序稳定。
- 权限与隔离：某个拒绝不执行；跨租户与权限标签不串线；需要确认的工具不并行。
- 持久化：一个成功另一个失败；执行前/执行中/执行后 Worker 中断；账本恢复与未知结果对账。
- 资源：数据库 Session 不跨线程共享，锁不会导致无意串行；并发数上限 2；取消、预算耗尽、超时均正确收尾。
- 兼容：旧版单工具模型协议、旧 Checkpoint、Verifier 的补证/工具声明校验、现有 MCP 回退规则。

## 四、明确不做

不引入流式提前执行，不支持写操作或测试构建并行，不引入多 Agent Swarm，不移除现有网关与持久化链路，也不要求变更 Worker 副本数。

## 五、回滚

关掉 `CODEAGENT_PARALLEL_READ_TOOLS_ENABLED` 后，**新任务**使用原有单工具路径。已保存的批次任务须按版本化恢复规则安全完成或停止，不能通过关闭开关将已有批次伪装成单工具记录。部署按现有发布/迁移流程执行。
