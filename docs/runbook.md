# CodeAgent 运维手册

AgentLoop checkpoint、幂等凭证、任务投递 Outbox 的迁移与恢复步骤见 [持久化执行与恢复](durable-agent-execution.md)。

## 启动前检查

1. 复制 `.env.example`，设置 PostgreSQL、JWT、confirmation、alert 和模型凭据。
2. 生产只读 SQL 必须配置独立 `READONLY_DATABASE_URL`，不可复用应用主角色。
3. 确认新任务版本是 `dynamic-agent-v1`；切换前排空旧版本任务（见“迁移与切换”）。
4. 若启用文件写入/执行，先准备隔离 source worktree、binding workspace pool 和 Sandbox 镜像；显式 Skills 目录只能包含已批准内容。

```powershell
docker compose config --quiet
docker compose --profile sandbox build sandbox-image
docker compose up --build -d
docker compose ps
Invoke-RestMethod http://localhost:8000/api/v1/health
```

## 基本运行检查

```powershell
docker compose logs --tail 100 api
docker compose logs --tail 100 worker
Invoke-WebRequest http://localhost:8000/metrics | Select-Object -ExpandProperty Content
```

重点观察：任务 stream 长度/pending、DLQ、MCP pending/拒绝/截断、任务耗时、失败数，以及 PostgreSQL 中 task/event/tool-call/outbox 状态是否一致。

## 任务积压或 Worker 无消费

1. `docker compose ps` 确认 PostgreSQL、Redis、API 和 Worker 都健康。
2. 查看 Worker 日志是否出现数据库连接、模型、MCP 启动或 consumer group 错误。
3. 检查 `codeagent_task_stream_pending_total`、`codeagent_task_dlq_total` 指标。
4. Worker 会周期执行 scheduled retry、stale running recovery、overdue retry recovery、`XAUTOCLAIM` 和 outbox flush；不要因为单条 pending 就手工复制消息。
5. 只有确认原消费者已退出后再重启 Worker；Ledger 和事件 sequence 会阻止重复副作用/事件漂移。

```powershell
docker compose restart worker
docker compose logs --tail 200 worker
```

## MCP 进程异常或超时

MCP stdio server 由 Worker 内的 client 管理。先检查日志中的 startup timeout、call timeout、result truncation 和 pending limit；不要绕过 MCP 直接调用本地 helper。

安全恢复顺序：

1. 暂停新任务或缩小流量。
2. 等待正在执行的低风险调用结束；对 `executing` Ledger 记录核对外部系统事实。
3. 重启 Worker，使 MCP 子进程重新创建。
4. 观察同一 `tool_call_id` 是否从 Ledger 返回既有 Observation；不得换 call id 盲目重试。

```powershell
docker compose restart worker
docker compose logs --since 5m worker
```

如果错误持续，验证 `python -m app.mcp.codeagent_server` 能在与 Worker 相同的镜像/环境启动，并检查 `CODEAGENT_MCP_*` 上限与工作目录。诊断完成后恢复流量。

## ToolCall 卡住

先只读查询任务、最近事件、Ledger 和 checkpoint：

```sql
SELECT id, status, runtime_version, retry_count, updated_at
FROM codeagent_tasks WHERE id = '<task_id>';

SELECT sequence, payload->>'event' AS event, created_at
FROM codeagent_task_events WHERE task_id = '<task_id>' ORDER BY sequence;

SELECT tool_call_id, tool_name, status, permission_action,
       confirmation_expires_at, updated_at
FROM codeagent_tool_calls WHERE task_id = '<task_id>' ORDER BY created_at;

SELECT checkpoint_version, pending_tool_call_id, created_at
FROM codeagent_task_checkpoints WHERE task_id = '<task_id>'
ORDER BY checkpoint_version DESC;
```

判断方式：

- `waiting_confirmation`：不是故障。确认卡仍有效时让原用户批准/拒绝；过期 token 不得续用，应让任务按产品流程重新产生确认。
- `approved` 且 task 为 `queued`：检查 Redis 入队与 Worker；恢复周期会重新派发持久化 queued marker。
- `executing`：先核对 MCP/外部系统是否已产生副作用，再决定人工处置。不要直接把状态改成 `received`。
- `succeeded/failed/canceled` 但任务未推进：检查 checkpoint、事件 sequence 和 Worker 异常；同一 canonical call id 恢复时会复用终态。

禁止直接 SQL 改 Ledger、token hash 或 checkpoint。若现有恢复逻辑无法安全处理，冻结任务并保留数据库、Redis 和日志证据后升级处理。

## Confirmation 异常

- `403`：核对 owner、tenant、permission tags、token 过期/签名；不要把 token 写进工单。
- `409`：通常代表已经消费或状态已迁移；刷新任务与事件，不应再次提交。
- 批准后 `500`：Ledger 可能已是 `approved` 而重新入队失败；保留状态，Worker 的 queued recovery marker 会重派发，不能再次确认。
- 拒绝后应看到 `canceled` 且 MCP 无调用；若出现副作用，按安全事故处理。

## AuditOutbox 积压

Gateway 同事务写 `codeagent_audit_outbox`，Worker recovery cycle 批量发布。积压不会授权工具，但会降低审计时效。

```sql
SELECT status, count(*) FROM codeagent_audit_outbox GROUP BY status;
SELECT id, aggregate_id, event_type, attempt_count, available_at, created_at
FROM codeagent_audit_outbox
WHERE status = 'pending'
ORDER BY created_at
LIMIT 100;
```

检查 Worker 的 `Published tool audit outbox` 日志、数据库锁/容量和事务失败。修复基础设施后让 Worker 自然 flush；不要先删 pending 行。高危工具事件若超过组织审计 SLO，应暂停相关工具流量。

## Checkpoint 恢复

`checkpoint_saved` 必须先于 `human_confirm_required`。Worker 恢复时读取最新 checkpoint，只接受 `state.snapshot_version=1` 且校验通过的运行快照，并核对 `pending_tool_call_id`。旧格式或损坏存档以 `invalid_checkpoint` 停止，不自动升级或重新开始任务：

- pending call 仍 waiting：保持暂停，不 retry、不 DLQ。
- 已批准：复用快照中的 `pending_decision` 及其工具调用编号，由网关核对 Ledger 并恢复执行；不要求模型重放原调用。
- 已拒绝/取消：形成安全终态，不执行 MCP。

恢复成功时应先出现 `checkpoint_resumed`。Runtime 直接恢复快照中已保存的消息与 Observation，并按 `next_turn` 继续；存在 `pending_decision` 时先复用该决策，同一调用不会重新规划或生成新 id。

若事件显示等待确认但没有 checkpoint，或 checkpoint 指向其他 task 的 call，立即冻结任务；这是状态完整性故障，不能靠重放 Redis 消息修复。

## DLQ

```powershell
python -m app.cli.replay_dlq --limit 20
python -m app.cli.replay_dlq --entry-id <redis-entry-id>
```

此命令仅重投同一个 task_id 的传输消息。failed/completed/cancelled 任务保持终态，Worker 会跳过并 ACK；它不是业务重跑。需要新的执行时，在核对原任务副作用后调用 `POST /api/v1/code-agent/tasks/{task_id}/fork`，请求体 `{"query":"新的执行要求"}`，得到关联 parent_task_id 的新 Task。不要原地重开终态，也不要将 unknown 副作用当成可重发。

重试耗尽与 dead_letter 投递意图同事务提交，Redis 恢复后由 dispatch outbox 补投。传输可能重复，消费者以 Task 事实为准。`--delete-after-replay` 只删除该条 DLQ 消息，不代表任务重新执行成功。`waiting_confirmation` 不应出现在 DLQ；若出现，优先排查 Worker 终态分类。

## 取消、租约与安全清理

`POST /api/v1/code-agent/tasks/{task_id}/cancel` 受 owner/tenant 鉴权约束。queued、waiting_confirmation 立即进入 cancelled；running 先记录 cancel_requested_at，模型返回、工具前后等安全点停止。已经发送的操作无法通过取消撤回，provider fact 和 unknown receipt 会保留。

Worker 以 execution_claim_id 续约，heartbeat_at/lease_expires_at 独立于普通更新时间。续约周期为运行超时的三分之一，最多 30 秒；过期 claim 不能续约或提交执行进度。旧数据无租约时暂以 updated_at 恢复；普通失败和超时接管共同遵守 CODEAGENT_MAX_RETRIES。

安全清理默认只预览，必须提供组织认可的、带时区的历史截止时间：

```powershell
python -m app.cli.prune_codeagent_transport --before 2026-09-01T00:00:00+00:00
# 检查预览后，以同样参数加 --apply；每次最多 1000 条。
```

它只清理终态 Task 的旧 published/canceled dispatch 记录，以及主 Redis Stream 中早于所有消费者组安全水位的已确认消息。Lua 原子检查所有组的 pending 和 last-delivered-id，无组则不删除。DLQ、未投递/未确认消息、审计、事件、checkpoint、codeagent_model_calls、side-effect receipt 均保留；后几项需要独立的归档与保留策略，本命令不代替归档系统。

可信 side-effect adapter 的 lookup 可返回 `MCPToolResult(status="failed", result={"error_code":"definite_failure", ...})` 表示确定失败；普通 failed/timeout 仍视为未知。即使携带 retry_safe，也只记录失败事实，不自动重新发送。没有可靠查询的未知结果仍需人工核查，不能通过普通审批按钮绕过。

## Sandbox 部署与故障

- 生产 mutation/execution 必须使用 Docker backend、隔离 task worktree、非 root、禁网、只读 rootfs、cap drop、no-new-privileges 和资源限额。
- `/mnt/user-data` 是 binding 专属读写快照；`/mnt/skills` 来自 `CODEAGENT_SANDBOX_SKILLS_ROOT` 且只读。不得挂载宿主 home、SSH/云凭据或其他目录到 Sandbox 容器。
- `CODEAGENT_SANDBOX_WORKSPACE_POOL_ROOT` 不得指向 repository root 或位于 Skills root 内；不要删除仍有任务树引用的 binding 目录。
- Docker 的 `CODEAGENT_SANDBOX_USER` 必须是非 root 数字 `UID:GID`。POSIX worker 必须有权把新建快照 `chown` 给该身份；否则 acquire 会 fail closed，不能改成 world-writable 绕过。
- `CODEAGENT_SANDBOX_IDLE_TTL_SECONDS` 到期只回收容器。容器回收后文件仍在 pool，下一次父/子任务调用会 lazy reacquire。
- 大文件写入按 `CODEAGENT_SANDBOX_TRANSFER_CHUNK_BYTES` 分块走 stdin。`sandbox_transport_failed` 时先保留现场并核对磁盘、mount 权限、`wc -c`/`sha256sum`，不要手工覆盖原文件。
- MCP call timeout 必须至少比 sandbox command timeout 多 15 秒。内部绝对 deadline 会覆盖排队、快照和容器冷启动；provider 按剩余时间压缩命令/文件操作时限。命令输出超过有界捕获上限会返回不可重试的 `sandbox_output_limit`，Docker provider 会 stop/start 清理仍在运行的进程。
- 复用既有容器时必须同时匹配当前 image ID、环境白名单、恰好两个批准的 bind、无 `CapAdd`/device、禁网、只读 rootfs、资源限制和 `/tmp` tmpfs；只匹配 label 不能作为复用证据。
- `sandbox_acquire_failed` 可暂时重试；`sandbox_context_missing/invalid`、`sandbox_path_readonly`、`sandbox_sensitive_path` 是 fail-closed 边界错误，不能降级为宿主读写。
- Worker 需要调用容器 runtime；应通过受限基础设施接口部署，不能把 Docker socket 暴露给 Sandbox 容器。
- 容器 daemon 不可用时关闭 mutation/execution 工具或暂停相关任务；不能切换 `local` backend 继续生产写入。

诊断 binding 与容器时只使用服务端任务记录：

```sql
SELECT id, parent_task_id, sandbox_binding_id, status
FROM codeagent_tasks
WHERE id = '<task_id>';
```

```powershell
docker ps -a --filter "label=codeagent.sandbox.binding=<sandbox_binding_id>"
docker inspect <container-name>
```

不要把客户端提交的路径或 binding 当作诊断事实。确认容器空闲后可释放它；不要同时删除 workspace pool 中的 binding 快照。

## 迁移与动态 Runtime 切换

迁移 `20260716_0005` 只改变新行的 server default；`20260716_0006` 将 `codeagent_tasks.topic` 扩为 4000 字符；`20260806_0007` 增加 parent/binding 字段，并把历史任务的 binding 回填为自身 id。执行前：

```sql
SELECT runtime_version, status, count(*)
FROM codeagent_tasks
WHERE status IN ('queued','running','waiting_confirmation')
GROUP BY runtime_version, status;
```

必须排空 `planner-executor-v1` 的 queued/running/waiting_confirmation 任务，再部署删除旧模块的版本。备份数据库后执行：

```powershell
alembic upgrade head
alembic current
```

回滚演练使用测试数据库执行目标 downgrade 再 `alembic upgrade head`。降级 `0007` 会丢失父子关系与 binding 身份，必须先排空 fork 任务树并保留映射；`0006` 降级会把列缩回 300 字符，必须先检查超长数据。应用回滚必须与相应版本镜像协调。

## 发布准入

```powershell
python -m compileall app tests alembic
python -m pytest -q
$env:CODEAGENT_GOLDEN_OFFLINE='1'
python -m app.cli.evaluate_golden_scenarios --catalog tests/fixtures/codeagent_golden_scenarios.json --output-dir build/golden --min-coverage 0.80 --require-p0 1.0
Set-Location frontend/console
npm.cmd ci
npm.cmd run build
```

此外必须完成 PostgreSQL + Redis + API + Worker 的真实异步成功、deny、ask/approve、ask/reject、恢复、重复确认和 Sandbox 场景，并核对 DB、Redis、WebSocket 三方状态一致。
