# AgentRuntime / DeepResearch 状态与恢复边界审计报告

日期：2026-10-20。范围：当前工作区源码、本轮实际修复与 pytest 验证。

本轮保留 `dynamic-agent-v1`、现有任务生命周期、Runtime Checkpoint、ToolCallLedger、ToolPolicyGateway 和 LangGraph 研究子图，没有新增表或研究 Checkpointer，没有提交或推送。

## 1. 当前架构审计结果

### 状态所有权

| 所有者 | 实际职责 | 源码依据 |
| --- | --- | --- |
| 任务状态管理层 | `CodeAgentTask.status/state_version/execution_claim_id/cancel_requested_at/retry_count`；状态迁移合法性、CAS、任务事件 | `app/services/persistence.py`：`transition_codeagent_task()`、`_conditional_task_update()`、取消和重试函数 |
| Worker | 消费队列、任务认领、心跳租约、过期恢复、重试调度；通过状态管理层更新任务 | `app/workers/codeagent_worker.py`：`process_queue_message()`、`_TaskHeartbeat`、`_recover_stale_task()`、`_schedule_retry_or_dead_letter()` |
| AgentRuntime | 动态决策循环、取消安全点、工具调用、Runtime 快照、观察回写、完成验证和终态提交 | `app/services/codeagent_agent_runtime.py`：`run()`、`_run_dynamic()`、`_tool_checkpoint_callbacks()`、`_commit_terminal()` |
| ToolPolicyGateway / Ledger | Schema、任务归属、RBAC、审批、预算、执行认领、调用幂等、结果审计和过期执行隔离 | `app/services/codeagent_tool_gateway.py`、`app/services/codeagent_tool_call_store.py` |
| DeepResearch | 研究轮次、检索范围、证据、缺口、冲突、质量、RAG 降级、`workflow_status` | `app/services/deepresearch_retrieval.py`：`DeepResearchState` 及图节点 |

“统一生命周期”不等于只有 AgentRuntime 一个调用方可以修改数据库。API 取消、Worker 重试和 Runtime 完成都调用现有状态管理层；DeepResearch 不参与顶层任务状态迁移。

### 已有合理设计与未发现的问题

- `build_deepresearch_retrieval_graph()` 使用 `graph.compile()`，没有持久化 Checkpointer。缓存的是编译图，每次调用创建新的业务 State；没有第二套顶层 Task/Run 状态机。
- DeepResearch 不导入任务模型或任务持久化接口，没有直接覆盖父任务状态、版本、重试次数或执行认领。
- `workflow_status="context_retrieved"` 表示研究流程返回结果，不代表证据充分，更不等于父任务完成。`retrieval_quality.status="insufficient"`、冲突和已知 RAG 降级原本就可以正常返回。
- `load_runtime_checkpoint()` 核验当前任务身份、`snapshot_version=1`、预算、决策和 Ledger 一致性。仅“没有快照”返回 `None`；损坏或旧格式停止为 `invalid_checkpoint`。本轮保持这些规则。
- Gateway 在 I/O 前提交执行意图与认领；结果回来后再次检查任务和工具认领。Runtime 在取消安全点停止后续工具调用。没有发现 DeepResearch 绕过 Gateway 的生产调用路径。
- Ledger 按租户、任务和调用 ID 唯一关联；已成功或失败的同一调用复用终态，不重发 MCP。新 Worker 可以重新认领未完成的只读调用；有副作用的调用仍走既有未知结果对账流程。

### 本轮确认并修复的问题

| 问题 | 修复前的具体行为 | 修复结果 |
| --- | --- | --- |
| 研究调用追踪不完整 | MCP 内部上下文缺少 `tenant_id/tool_call_id/permission_tags`，研究执行不能完整关联 Ledger | Gateway 从已验证任务上下文绑定这些字段，沿已有内部传输通道进入研究执行 |
| RAG 身份未随父任务传递 | 外部 RAG 请求始终使用全局租户和权限配置 | 任务执行使用可信上下文中的租户和权限；独立调用保持配置兼容 |
| 研究执行不消费 MCP 截止时间 | MCP Client 虽会超时，但同步子图仍可能继续补检或把迟到第三轮结果当成功 | 传递统一 deadline；检索前后、完成和返回前检查；HTTP timeout 收紧至剩余时间 |
| MCP 启动等待预算独立 | 较短 Runtime/MCP deadline 不能限制较长 startup 等待 | 启动与排队、工具 I/O 共用 deadline，较短期限先到时返回 `mcp_call_timeout` |
| 内部异常误标为参数错误 | 检索索引内部 `ValueError` 被通用适配层转成 `MCP_INVALID_ARGUMENTS` | 入参验证在执行前完成；内部失败返回 `deepresearch_execution_failed` |
| 同步研究阻塞协议事件循环 | async MCP handler 直接调用同步 `graph.invoke()` | 仅研究工具移入 `asyncio.to_thread()`，协议事件循环可以响应消息 |
| 追踪日志未实际启用 | 子进程入口没有配置 INFO 日志，研究调用标识不输出 | MCP 入口配置结构化 stderr 日志，stdout 只保留 MCP 帧 |

新增边界回归覆盖以上修复；第三轮 deadline、启动等待和日志配置等问题均记录过修复前失败、修复后通过的结果。线程不能强制中断同步 Python 检索的问题属于明确保留的限制。

## 2. 本轮修改文件

工作区开始时已有大量未提交修改。以下仅列本轮增量；开始时的已跟踪 `app/tests` 文件副本保存在 `D:/Temp/vibe-deepresearch-20261019-baseline`。

| 文件 | 修改内容与原因 | 接口影响 |
| --- | --- | --- |
| `app/services/model_governance.py` | 复用 `ModelCallContext` 增加可选可信租户、调用 ID、权限标签；校验内部运输元数据；增加共享截止时间读取 | 内部上下文向后兼容；旧预算字段仍可接收；不新增表 |
| `app/services/codeagent_tool_gateway.py` | 在已完成授权和认领后绑定上下文，确保身份来自持久化任务边界 | 公开工具参数不变；不把身份混入模型参数、Ledger 参数或审计参数 |
| `app/services/codeagent_mcp_client.py` | 计算包含启动、排队的有效 deadline；为研究传输 deadline；清除普通参数中的伪造 deadline；限制启动等待并清除回显 | 公开工具 Schema 不变；较短调用预算现在能更早返回超时 |
| `app/mcp/codeagent_server.py` | 内部目录接受研究 deadline；研究调用移出协议循环；配置 stderr JSON 日志 | stdio 内部可选字段增加；返回封装保持兼容 |
| `app/services/deepresearch_retrieval.py` | 明确业务 State 所有权；检索前后检查 deadline；开始日志只记录既有调用标识 | `run_deepresearch_retrieval()` 签名、成功结果字段及 `workflow_status` 不变 |
| `app/services/rag_knowledge_client.py` | 外部请求使用已验证租户/标签；HTTP timeout 支持剩余小数秒；迟到返回不能被降级为证据不足 | HTTP 请求字段不变；任务身份值正确传递；无任务调用保留原配置行为 |
| `app/services/codeagent_mcp_tools.py` | 复用内部 deadline；先验证入参，再区分超时、执行异常、质量不足和已知降级 | 正常返回兼容；新增结构化执行错误码，未知 scope 仍为参数错误 |
| `tests/test_deepresearch_runtime_boundaries.py` | 新增 27 项边界回归，覆盖真实 Gateway、Ledger、MCP 适配层、StateGraph、Runtime 和 Worker；另含真实 stdio 子进程测试 | 无外部接口影响 |
| `tests/test_codeagent_mcp_backpressure.py` | 测试替身接受 `_ensure_started()` 新增的可选 deadline 参数 | 保留背压断言强度 |
| `docs/superpowers/plans/2026-10-19-deepresearch-runtime-boundaries.md` | 实施约束、范围和执行记录 | 文档 |
| 本报告 | 源码审计、恢复语义、验证及交付说明 | 文档 |

已对照本轮基线校验：`codeagent_agent_runtime.py`、`codeagent_execution_store.py`、`codeagent_tool_call_store.py`、`codeagent_worker.py`、`app/db/models.py` 本轮内容未改动。已有用户修改保留。

## 3. 调用链、状态与恢复边界

```mermaid
flowchart TD
    userRequest["用户请求"] --> task["CodeAgentTask"]
    task --> worker["Worker 认领与租约"]
    worker --> runtime["AgentRuntime dynamic-agent-v1"]
    lifecycle["现有任务状态管理层：status、CAS、取消、重试"] --- task
    lifecycle --- worker
    lifecycle --- runtime
    runtime --> gateway["ToolPolicyGateway：参数、权限、预算"]
    gateway --> ledger["ToolCallLedger：调用 ID 与执行认领"]
    ledger --> client["MCP Client：可信上下文与共享 deadline"]
    client --> server["stdio Server：研究执行线程"]
    server --> research["DeepResearch StateGraph：轮次、证据、缺口、冲突"]
    research --> retrieval["本地检索或外部 RAG：剩余 timeout 与可信租户"]
    retrieval --> research
    research --> result["工具结果：执行状态、研究质量、RAG 状态"]
    result --> gateway
    gateway --> observation["ToolObservation"]
    observation --> checkpoint["Runtime Checkpoint 与任务事件"]
    checkpoint --> runtime
    ledger -. "完成或失败：复用结果；未完成只读调用：新认领可重检" .-> gateway
    checkpoint -. "身份和版本校验后恢复决策" .-> runtime
```

研究子图内部仍是 `initial_search → reader → gap_analyzer`，按质量选择 `replanner → next_search`、`conflict_verification_search` 或 `complete`。没有改变图拓扑。

可信关联是 `CodeAgentTask.id → Ledger.(tenant_id, task_id, tool_call_id) → 内部 MCP 上下文 → 研究开始日志/检索上下文 → ToolObservation.tool_call_id`。`execution_claim_id` 标记父任务 Worker 认领；Ledger 自己的工具执行认领仍单独用于 Fencing，不与父认领混用。

### 四种重试/恢复不是同一回事

| 情况 | 当前行为 |
| --- | --- |
| 同一已成功 ToolCall 重复投递 | 复用 Ledger 结果，不再调用 MCP，不重复扣工具预算、不追加第二条执行完成审计 |
| 同一已失败 ToolCall 重复投递 | 复用失败结果及错误信息；不会把已记录的超时当作“未执行”重新发送 |
| Worker 在研究第三轮中断、Ledger 仍 executing | 新任务认领可接管该只读调用；复用原调用 ID，整次研究从第一轮开始 |
| 研究完成后模型临时故障触发 Worker 重试 | 从 Runtime Checkpoint 恢复已观察结果，不重跑研究；本轮真实 Worker 测试覆盖 queued → running → completed |

没有研究中间轮次持久化，所以不能声称“第三轮超时后精确从第三轮恢复”。允许重做的只读检索会再次消耗真实计算/网络资源；同一 Ledger 预算记录不重扣，并不等于外部检索物理上只运行一次。

### 取消和迟到结果

- 父任务取消由 Runtime 安全点和任务状态层处理，阻止后续工具调用与成功终态。
- 已在执行中的同步研究不轮询父任务数据库，不能保证取消立刻打断检索；通常在返回或既有 MCP 超时后由 Runtime 处理取消。
- MCP 超时取消协议调用、隔离会话代次；研究线程协作检查 deadline。过期结果不作为成功研究返回。
- 若取消时工具已经完成，Ledger 可保留真实执行事实，但不会写回父任务成功状态。
- 新 Worker 已取得工具执行权后，旧执行响应在 Gateway 被拒绝，不能覆盖新结果。

### 结果语义保持兼容

| 场景 | 工具状态 | 业务字段 |
| --- | --- | --- |
| 正常完成但证据不足或存在冲突 | MCP `success` / Observation `succeeded` | `retrieval_quality.status=insufficient`，保留 gaps/conflicts，`workflow_status=context_retrieved` |
| RAG 不可用、禁用或坏响应，完成了既有降级策略 | 正常返回 | `rag_status` 和 `fallback_strategy` 明确披露；不能把它解释为正常 RAG 的零命中 |
| Runtime/MCP deadline 耗尽 | `failed` | `mcp_call_timeout`；不伪造已完成研究或证据质量 |
| 子图或索引内部异常 | `failed` | `deepresearch_execution_failed` |
| 模型参数非法、未知 scope | `failed` / `invalid_arguments` | `MCP_INVALID_ARGUMENTS` 或 Gateway 的 `INVALID_TOOL_ARGUMENTS` |

没有机械增加 `tool_execution_status/research_quality` 等同义字段。研究完整 State 不新增持久化副本，日志仅保存标识；Runtime 仍按既有格式保存有界 ToolObservation 和消息。既有 Ledger、快照、事件中的有界结果重复尚未改成引用存储，因为那涉及恢复格式和消费协议调整。

## 4. 测试结果

使用解释器 `D:/anaconda3/envs/dev/python.exe`。最初在受限 Windows 环境运行时出现 pytest 临时目录创建/清理 `PermissionError`；该次运行不记为通过。改用获准的本机执行和隔离临时目录，关闭 pytest 缓存后完成验证。

用户指定的六组测试已逐条运行，合计 **69 passed、0 failed**。下列命令使用同一解释器和参数，临时目录彼此隔离：

```powershell
$testPython = 'D:\anaconda3\envs\dev\python.exe'
$testOptions = @('-o', 'addopts=', '-q', '--tb=short', '-p', 'no:cacheprovider')
& $testPython -m pytest tests/test_deepresearch_scopes.py @testOptions --basetemp=D:/Temp/vibe-research-check-scopes
& $testPython -m pytest tests/test_codeagent_agent_runtime.py @testOptions --basetemp=D:/Temp/vibe-research-check-runtime
& $testPython -m pytest tests/test_codeagent_runtime_parity.py @testOptions --basetemp=D:/Temp/vibe-research-check-parity
& $testPython -m pytest tests/test_codeagent_mcp_cancellation.py @testOptions --basetemp=D:/Temp/vibe-research-check-cancellation
& $testPython -m pytest tests/test_codeagent_task_controls.py @testOptions --basetemp=D:/Temp/vibe-research-check-controls
& $testPython -m pytest tests/test_state_transition_retry.py @testOptions --basetemp=D:/Temp/vibe-research-check-retry
```

| 测试文件或范围 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: |
| `tests/test_deepresearch_scopes.py` | 9 | 0 | 0 |
| `tests/test_codeagent_agent_runtime.py` | 9 | 0 | 0 |
| `tests/test_codeagent_runtime_parity.py` | 1 | 0 | 0 |
| `tests/test_codeagent_mcp_cancellation.py` | 6 | 0 | 0 |
| `tests/test_codeagent_task_controls.py` | 20 | 0 | 0 |
| `tests/test_state_transition_retry.py` | 24 | 0 | 0 |
| 新增 `tests/test_deepresearch_runtime_boundaries.py` | 27 | 0 | 0 |
| 修改 `tests/test_codeagent_mcp_backpressure.py`，已纳入定向回归和最终全量 | 4 | 0 | 0 |
| 最终全量 pytest，包含以上各组 | **1006** | **0** | **4** |

新增测试单独运行 **27 passed in 12.31s**。最终全量运行 **1006 passed, 4 skipped in 112.33s**；JUnit 共收集 1010 项，`errors=0`、`failures=0`。数量存在包含关系，不应将全量结果与各组相加。

新增测试复现命令：

```powershell
& $testPython -m pytest tests/test_deepresearch_runtime_boundaries.py @testOptions --basetemp=D:/Temp/vibe-research-check-boundaries
```

最终全量验证实际命令：

```powershell
& 'D:\anaconda3\envs\dev\python.exe' -m pytest -o addopts= -q -rs --tb=short -p no:cacheprovider --basetemp=D:/Temp/vibe-research-final-full-20261020 --junitxml=D:/Temp/vibe-research-final-full-20261020.xml
```

原始证据：[完整 pytest 日志](D:/Temp/vibe-research-final-full-20261020.log)、[JUnit XML](D:/Temp/vibe-research-final-full-20261020.xml)。本轮基线差异已逐文件自查，`git diff --check` 通过；未暂存、提交或推送。

4 项跳过原因：

- `tests/test_codeagent_sandbox_docker_integration.py:49`，2 项：Docker Desktop Linux engine 管道不可用。
- `tests/test_codeagent_sandbox_paths.py:90`，1 项：当前 Windows 用户环境不支持创建符号链接。
- `tests/test_codeagent_sandbox_paths.py:258`，1 项：当前平台不支持 POSIX ownership。

新增测试的关键边界：

- 模型伪造 `task_id/tenant_id/tool_call_id/execution_claim_id/permission_tags` 或内部字段被公开 Schema 拒绝，尚未进入 Ledger 或 MCP。
- 跨 MCP 工作线程/服务端上下文清空后，研究与 RAG 仍得到真实父任务身份；全局管理员标签不会取代任务的 public 标签。
- 证据不足、RAG 降级正常返回，不修改父任务 status/version/claim/retry_count。
- 前两轮成功、第三轮超过 deadline 返回执行失败；失败 Ledger 重放不再检索。
- 实际 MCP 超时与迟到第三轮结果隔离，后续工具仍可成功。
- Runtime 取消后的迟到结果、Worker 接管后的旧响应、第三轮中断后的整次重检。
- 真实 Worker 在模型临时失败后恢复研究 Observation；Checkpoint 身份/版本校验由现有全量恢复测试覆盖。
- 显式启用研究预算策略时，重复投递复用预算预留记录。
- 实际 SDK handler 不阻塞事件循环；真实 stdio 子进程返回公开兼容结果，追踪日志写 stderr、不含原始查询。

未覆盖或未执行：

- PostgreSQL/Redis 独立服务集成脚本不是默认 pytest 收集项，本轮未执行；SQLite 测试不能证明 PostgreSQL 行锁的实际竞争行为。
- 没有连接真实外部 RAG、真实模型提供方或生产租户数据；已验证请求运输边界，未声称上线验收。
- Docker 集成和当前 Windows 不支持的平台测试共跳过 4 项，原因见上表后说明；跳过不记为通过。
- 独立代码审查子代理因账户额度限制未能完成；已执行本轮基线逐文件自查，不将其记为独立审查通过。

## 5. 剩余问题和优先级

| 优先级 | 分类 | 结论 |
| --- | --- | --- |
| P0 | 当前设计合理，无需修改 | 单一顶层生命周期、任务 CAS/Lease/Fencing、严格 Checkpoint、Gateway 边界保留；没有发现研究子图写父任务状态 |
| P1 | 已修复 | 父任务/工具调用追踪、RAG 租户与权限传递、内部上下文校验、stdout/stderr 协议隔离 |
| P1 | 需要进一步验证 | 真实 PostgreSQL 并发抢占、真实外部 RAG 对任务权限标签的端到端执行效果 |
| P2 | 已修复 | 研究共享 deadline、HTTP timeout 收紧、MCP 启动等待、执行失败与质量不足分类 |
| P2 | 当前设计合理，无需修改 | 无独立研究 Checkpointer；只读中断整次重检，已完成或失败调用终态重放 |
| P2 | 后续可优化 | 更强的主动取消协议；同步 I/O 严格进程级中止；既有有界结果按 Ledger 引用压缩 |

HTTP socket timeout 不是严格的整次请求墙钟上限；第三方传输若不响应 timeout、同步本地索引卡死或响应持续慢速到达，协作 deadline 不能强杀线程。MCP Client 的外层超时和会话隔离仍是调用方边界，关闭/重建也有额外清理耗时。本轮不把这些限制描述为已消除。

## 6. 面试与简历素材

**问题 1：AgentRuntime 和 LangGraph 都有 State，为什么没有合并？**

口述答案：它们管理不同维度。Runtime 管任务执行、工具授权、账本和恢复；LangGraph 只管单次研究的证据、轮次和缺口。我们先追源码，确认研究子图没有任务表写入，也没有独立持久化 Checkpointer，因此保留两种 State。通过已有 Gateway、Ledger 和可信 MCP 上下文把两层关联起来，避免为了统一对象而破坏现有执行链路。

**问题 2：研究第三轮超时，重试时怎样保证幂等？**

口述答案：先看持久化事实。若同一 ToolCall 已记录成功或失败，重复投递直接复用结果。若 Worker 中断时仍是 executing，新 Worker 可以凭新的任务和工具认领重做只读检索，旧响应受 Fencing 限制。研究本身没有轮次 Checkpointer，所以重做从第一轮开始。测试覆盖了第三轮中断、同一 Ledger 接管和旧结果不能覆盖新结果，不能把它说成精确续传或物理执行一次。

**问题 3：父任务取消或超时怎样传播到同步研究？**

口述答案：取消由 Runtime 安全点和任务状态层控制，防止后续工具和成功终态；已运行的同步 Python 检索不能立即强杀。我们把研究移出 MCP 协议事件循环，并贯通 Runtime、MCP 和 HTTP 的共享截止时间，在检索前后检查。客户端超时隔离旧会话，Gateway 再检查执行认领。测试证明取消和迟到结果不能让父任务重新成功，但同步线程的即时终止仍不是已实现能力。

可使用的简历表述：

> 在现有 AgentRuntime 中补齐 Gateway → MCP → DeepResearch 的可信执行标识与租户权限传递，贯通共享截止时间并区分工具执行失败、研究质量不足和 RAG 降级；通过真实状态迁移、Ledger、Checkpoint、Worker 及 stdio 边界回归，验证取消迟到结果隔离、重复投递复用和只读中断恢复。

不要写“实现研究第三轮精确恢复”“所有工具 exactly-once”“Python 同步检索即时取消”或“已通过生产 PostgreSQL/RAG 验收”。
