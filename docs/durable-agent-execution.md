# AgentLoop 持久化执行与恢复

本次改造保留 `dynamic-agent-v1`、ToolPolicyGateway、Redis Streams、审批 API 和 WebSocket 事件回放。新增每轮 checkpoint、副作用凭证和任务投递 Outbox。

## 上线与迁移

先停止旧 API/Worker 写入，备份数据库，使用项目环境执行迁移，再启动新版 API/Worker：

```powershell
python -m alembic upgrade head
```

新增 revision `20261013_0010`，前置 revision `20260811_0009`。新增表 `codeagent_side_effect_receipts`、`codeagent_task_dispatch_outbox`；工具账本新增 `side_effect_key`、`task_execution_claim_id`，并允许 `outcome_unknown` 状态。`create_all()` 不能替代已有数据库的 Alembic 迁移。不要让旧 Worker 与新 Worker 混跑。

无需新增环境变量。现有 MCP 大小限制、上下文信任策略、预算、审批与 Worker 恢复周期继续生效。降级迁移会拒绝尚未确认的副作用和未投递完的 dispatch，避免直接删除恢复依据。

## 执行与恢复边界

- 模型决策、待执行工具意图、工具观察和成功终态都会持久化 checkpoint。恢复保留消息、证据、轮次和已记录的执行耗时；停机及等待审批的时间不计入执行耗时。进程被强杀前尚未记录的在途耗时不能精确恢复。
- 决策已提交时直接继续待执行工具；结果已提交时复用工具账本；成功终态同时提交任务状态、结果、assistant 消息、checkpoint、事件和审计意图，重复消费不再生成一条回复。
- 新 Worker 可重新执行旧 Worker 未提交结果的只读调用。仍在执行或结果未知的写操作进入 `manual_review`，保留待执行决策，不自动重发。
- checkpoint 校验任务、租户、用户、权限、版本及已有工具证据。当前只接受 `state.snapshot_version=1` 的运行快照；已有存档缺少版本、版本不受支持或内容损坏时，以 `invalid_checkpoint` 停止，不自动升级，也不会作为新任务重新调用模型或工具。只有没有 checkpoint 的任务才初始化新执行。已有数据库记录保留。旧 Worker 延迟返回时可保存提供方结果，不能覆盖接管者的任务进度。
- 模型决策、工具意图、工具结果分别使用短事务；对应 checkpoint、事件、审计与状态一起提交。模型与外部工具调用发生在事务外。WebSocket 按已提交的 sequence 回放；传输协议保持原样。

## 幂等键与补偿查询

默认 `apply_patch`、`run_test`、`run_build` 以持久化任务中的操作实例、workspace binding 和规范化参数构造幂等键；测试/构建还关联已成功的实际 patch 凭证。这避免把同一 workspace 中两个独立修改任务误认成一个操作。它不保证不同任务代表同一业务请求。

跨任务业务去重由服务端注册的 `SideEffectAdapter` 提供。例如真实退款工具可以使用租户范围内的订单/工单/操作版本作为 key，不能使用 Worker claim 或模型自报的身份。当前项目没有接入真实退款、支付或发信服务。

```python
from app.services.codeagent_side_effects import SideEffectAdapter, reconcile_side_effects
from app.services.codeagent_tool_gateway import ToolPolicyGateway

# derive_key 必须校验并绑定可信业务身份；同一 key 的参数必须完全一致。
# send(name, arguments, context, key) 把 key 传给提供方的幂等接口。
# lookup(key, context) 仅查询，返回 MCPToolResult 或 None；不得调用发送接口。
adapters = {"registered_business_tool": SideEffectAdapter(
    key_builder=derive_key,
    send=send_with_provider_idempotency_key,
    lookup=query_provider_result,
    send_timeout_seconds=20,
    lookup_timeout_seconds=5,
)}
gateway = ToolPolicyGateway(db=db, side_effect_adapters=adapters)
reconcile_side_effects(db, adapters=adapters)
```

这是服务端接入示例，需同时在工具注册表/RBAC 中注册工具，并在执行和 Worker 恢复两侧注入同一组 adapters。默认 Worker 只注册内置 sandbox 工具，没有可信的提供方查询接口，因此未知结果会停留在人工核实状态。`send`/`lookup` 不应捕获 SQLAlchemy Session；它们在有上限的后台线程中运行，使用传入的不可变身份信息访问提供方。超时无法取消已发生的外部操作，所以超时结果必须保持未知。

同一租户、工具、业务 key 的成功结果可以复用；参数不同则拒绝。提供方查询结果同样经过工具身份、JSON、大小及信任策略校验。查询不到、查询超时或策略不可用时保留人工核实，不把普通审批当作重新发送许可。这提供可恢复的幂等保护，不承诺外部系统的 exactly-once。

提供方迟到的成功或确定失败结果，也会由恢复周期从已保存的凭证中恢复同一业务 key 下的等待任务；旧 Worker 只记录事实，不直接恢复任务。Sandbox 传输中断、超时、执行异常和输出上限导致的中断按未知结果处理，普通非零退出与执行前的明确拒绝仍作为确定失败。

## Redis 中断与运行检查

任务创建、fork、审批和重试状态与 dispatch 意图一起入库，再投递 Redis。Redis 暂时不可用时，创建接口返回已持久化的 `queued` 任务；待投递记录由 Worker 恢复周期重试。投递后尚未确认就崩溃时可能重复投递，任务 claim、checkpoint 与工具凭证负责去重。

可按租户和 task_id 检查以下持久化数据：

| 数据 | 检查重点 |
| --- | --- |
| `codeagent_task_checkpoints` | 最新版本、phase、next_turn、pending_decision |
| `codeagent_tool_calls` | executing/outcome_unknown、工具和任务的执行 claim、side_effect_key |
| `codeagent_side_effect_receipts` | 同一业务 key 的结果、状态、来源工具调用 |
| `codeagent_task_dispatch_outbox` | pending/publishing、available_at、attempt_count、last_error |
| `codeagent_task_events` / `codeagent_audit_outbox` | 已提交的执行事实、连续 sequence、待发布审计 |

`manual_review` 复用任务的 `waiting_confirmation` 状态并写入明确的事件/last_error，不增加任务状态枚举。操作员应先核实提供方事实并接入只读查询；不要删除凭证、复制任务或手改为 queued 来重发未知操作。本次未增加人工核实控制台/API。

## 验证

```powershell
python -B -m pytest -o addopts='' -q -p no:cacheprovider tests/test_codeagent_durable_execution.py tests/test_codeagent_side_effects.py tests/test_codeagent_reconciliation_safety.py tests/test_codeagent_execution_atomicity.py tests/test_codeagent_dispatch_outbox.py tests/test_codeagent_durable_migration.py
python -B -m pytest -o addopts='' -q -ra -p no:cacheprovider
```

Docker 启动后，可单独复测真实沙箱：

```powershell
python -B -m pytest -o addopts='' -q -ra -p no:cacheprovider tests/test_codeagent_sandbox_docker_integration.py
```

真实 PostgreSQL/Redis 验收使用另一个显式入口，不随默认 pytest 收集：

```powershell
python -B tests/run_durable_services.py
```

此入口要求本机已有 `postgres:16-alpine` 和 `redis:7-alpine` 镜像及 Docker 访问权限。它创建随机命名的临时容器，仅绑定本机随机端口，使用临时数据库凭据；每个用例使用独立 PostgreSQL schema 和 Redis stream，结束后删除本次容器及匿名卷。它不读取项目 `.env`，不迁移现有业务数据库，也不操作现有服务。失败时返回非零退出码。

测试包含进程中断模拟、响应丢失、旧 Worker 延迟返回、回滚故障注入、审批与预算、只读恢复、查询修复、投递重复和迁移往返。默认回归使用 SQLite；显式服务验收使用真实 PostgreSQL/Redis 和独立数据库连接，并复用相同恢复与幂等断言。模型和外部业务提供方仍使用可观测 fake；这些测试不等同于真实业务提供方、实际 Worker 进程强杀或 Redis 主从故障切换验收。Docker 未运行时，默认回归中的 Docker 沙箱测试会跳过；显式服务入口会报错。上线前仍需在目标部署环境复验。

整体代码审查指出的两项重要问题（迟到结果不能恢复挂起任务、Sandbox 真实错误码误判）均增加故障测试后修复。以下评估边界保留：数据库被人为改写时，messages/terminal_event 的内容真实性尚未做完整交叉重建；WebSocket 遇到可重试 `failed` 事件结束当前连接是原有行为，调用方仍需重连读取后续事件。上述两点不计作本次新增功能的运行验证。
