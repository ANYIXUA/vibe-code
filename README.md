# CodeAgent 混合 Agent Runtime

CodeAgent 是一个本地优先、策略先行的研发智能助手后端。当前生产执行路径只有 `dynamic-agent-v1`：模型在受限轮次内动态选择工具，但每一次调用都必须经过 `ToolPolicyGateway`、持久化 `ToolCallLedger`、异步 `AuditOutbox` 和 MCP 边界；写文件、应用补丁、运行测试或构建还必须进入隔离 Sandbox。旧的固定 Planner/Executor 工作流已移除，历史任务不会被静默改写或回退执行。

## 核心能力

- 动态 Agent Loop：模型只输出结构化 `call_tool` 或 `finish` 决策，并受轮次、总时限、单次模型时限、上下文和 Observation 大小限制。
- 硬策略网关：Schema、租户/用户/角色/Agent Profile、permission tags、risk `allow/ask/deny`、参数边界和幂等状态统一在 MCP 前检查。
- 可恢复人工确认：`ask` 工具先写 Ledger、审计决策和 checkpoint，再进入 `waiting_confirmation`；批准/拒绝只消费一次 token，并从同一 canonical `tool_call_id` 恢复。
- 证据门禁：Verifier 在回答前检查工具事实、代码引用以及修改任务的 `patch -> diff -> test/build` 证据，不允许“未执行却声称成功”。
- 任务树 SandboxProvider：根任务与 fork 后代共享持久化 sandbox binding；工具只访问 `/mnt/user-data`（读写）和 `/mnt/skills`（只读），后端可在工具层零改动地替换。
- 隔离 Coding Tools：lazy acquire 后提供文件读取、分块原子补丁、diff、测试和构建；Docker provider 禁网、非 root、只读根文件系统、最小权限和资源限额。
- DeepResearch、本地 RAG 与代码索引：全部作为 MCP 工具暴露，Runtime 不直连本地 helper。
- 异步控制面：PostgreSQL 保存任务、事件、Ledger、checkpoint 与 outbox，Redis Streams 承载任务、恢复和 DLQ，WebSocket 支持历史回放与实时 follow。
- 安全控制台：展示公开决策摘要、风险和确认卡片，不渲染 confirmation token、密钥或隐藏推理。

## 唯一执行链路

```text
Console / API
  -> PostgreSQL task + Redis Streams
  -> Worker -> AgentRuntime(dynamic-agent-v1)
  -> structured model decision
  -> ToolPolicyGateway
       -> ToolCallLedger + AuditOutbox
       -> allow | waiting_confirmation | deny
  -> MCP Client -> MCP Server
       -> retrieval/index/read-only tools
       -> Sandbox coding tools
  -> Verifier -> answer_generated -> completed
  -> persisted events -> WebSocket / Console
```

## 关键文档

- [架构说明](docs/codeagent-architecture.md)
- [架构图](ARCHITECTURE_DIAGRAM.md)
- [时序图](SEQUENCE_DIAGRAM.md)
- [API 参考](docs/api-reference.md)
- [运维手册](docs/runbook.md)
- [Agent Profile](docs/opencode-agent-profiles.md)
- [RBAC 策略](docs/rbac-policy.md)
- [模型治理](docs/model-governance.md)
- [RAG 质量门禁](docs/rag-quality-gate.md)

## 本地运行

PowerShell：

```powershell
Copy-Item .env.example .env
# 分别运行三次，为 JWT_SECRET_KEY、ALERT_WEBHOOK_TOKEN 和
# CODEAGENT_CONFIRMATION_SECRET 生成独立随机值，并手动写入 .env。
python -c "import secrets; print(secrets.token_urlsafe(48))"
# 同时为 POSTGRES_PASSWORD 与 Grafana 管理账号设置独立强凭证。
docker compose up --build
```

仓库和示例文件不会提供可运行的密钥、数据库密码或登录账号。首次启动前必须填写上述必填值；生产 Compose 还要求 `GRAFANA_ADMIN_USER`、`GRAFANA_ADMIN_PASSWORD`，以及 `MODEL_API_KEY` 或 `QWEN_API_KEY`。如需创建初始登录用户，显式设置 `AUTH_BOOTSTRAP_ENABLED=true`、`AUTH_BOOTSTRAP_USERNAME` 和至少 16 位的 `AUTH_BOOTSTRAP_PASSWORD`。默认关闭 bootstrap，登录接口永远不会隐式创建账户；也可以使用 `python -m app.cli.create_user` 创建用户。

部署前把密钥写入本机 `.env` 或密钥管理系统，绝不提交到仓库。分别运行三次下列命令，为 JWT、告警 webhook 与确认 token 生成互不复用的值：

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

运行时由入口显式创建并关闭数据库池、Redis 和模型网关；不允许模块导入时建立全局连接。`ContextVar` 通过 `bind_runtime` 为每个请求、Worker 消费循环和 MCP 入口绑定当前 RuntimeResources，并在退出时 `reset` 到先前上下文：请求只借用已启动的应用资源，入口只关闭自己创建的资源，不能把连接或设置泄漏给下一请求。数据库池容量可通过 `DB_POOL_SIZE`、`DB_MAX_OVERFLOW`、`DB_POOL_TIMEOUT_SECONDS`、`DB_POOL_RECYCLE_SECONDS` 和 `DB_POOL_PRE_PING` 调整。Worker 的任务与循环退避、WebSocket 事件查询的短轮询退避、状态冲突重试分别使用 `CODEAGENT_*`、`WORKER_ERROR_BACKOFF_*`、`WEBSOCKET_POLL_*` 和 `STATE_TRANSITION_*` 环境变量；旧的 `SSE_POLL_*` 名称仅作为迁移期兼容别名。完整含义见 [API 参考](docs/api-reference.md)。Alembic 迁移从经验证设置注入 DSN，`alembic.ini` 不含可执行数据库默认值或凭证。

发布编排应先等待 `GET /api/v1/ready` 成功：它会验证策略文件仍可稳定读取。策略丢失、无效或读取不稳定时，工具授权与 readiness 都 fail closed，API 返回 `POLICY_UNAVAILABLE`；仅 `GET /api/v1/health` 可用于查看进程与策略快照，不能替代接流量门禁。

常用入口：

- API 健康检查：`GET http://localhost:8000/api/v1/health`
- Prometheus：`GET http://localhost:8000/metrics`
- 控制台：`http://localhost:8000/console/`
- 工程进展：`http://localhost:8000/console/progress.html`

启用修改/执行类工具前，必须先构建 Sandbox 镜像并为每个任务提供隔离工作区：

```powershell
docker compose --profile sandbox build sandbox-image
```

Sandbox 的公开路径固定为：

| 虚拟路径 | 权限 | 内容 |
| --- | --- | --- |
| `/mnt/user-data` | 读写 | `sandbox_binding_id` 专属项目快照，父子任务共享 |
| `/mnt/skills` | 只读 | `CODEAGENT_SANDBOX_SKILLS_ROOT` 显式批准的 Skills；空配置即空目录 |

`CODEAGENT_SANDBOX_IDLE_TTL_SECONDS` 控制空闲容器释放，工作区不会随容器删除；`CODEAGENT_SANDBOX_TRANSFER_CHUNK_BYTES` 控制 base64 stdin 分块，避免大文件进入 argv。`CODEAGENT_SANDBOX_WORKSPACE_POOL_ROOT` 保存 binding 快照。Docker 的 `CODEAGENT_SANDBOX_USER` 必须使用非 root 数字 `UID:GID`，allocator 会在 POSIX 主机把快照所有权配置给该身份。`CODEAGENT_MCP_CALL_TIMEOUT_SECONDS` 必须比 `CODEAGENT_SANDBOX_TIMEOUT_SECONDS` 至少多 15 秒；MCP 会把排队后的绝对 deadline 传到 provider，cold acquire 后按剩余时间缩短命令超时并保留清理窗口。生产环境还必须设置 `MODEL_API_KEY` 或 `QWEN_API_KEY`；仅设置 coding-tool 开关不够，`CODEAGENT_SANDBOX_BACKEND=docker` 和 `CODEAGENT_SANDBOX_WORKSPACE_ISOLATED=true` 是生产写入/执行的强制条件。

已有任务可通过 `POST /api/v1/code-agent/tasks/{parent_task_id}/fork` 创建子任务。子任务继承父任务的安全边界和 sandbox binding，客户端不能指定 binding 或宿主路径。

## 控制台构建

```powershell
Set-Location frontend/console
npm.cmd ci
npm.cmd run build
```

构建产物由 FastAPI 从 `app/static/console` 托管。

## 测试与准入

完整后端测试：

```powershell
python -m compileall app tests alembic
python -m pytest -q
```

Golden Gate 必须离线运行，场景自动化覆盖率不得低于 80%，P0 必须 100% 通过：

```powershell
$env:CODEAGENT_GOLDEN_OFFLINE='1'
python -m app.cli.evaluate_golden_scenarios `
  --catalog tests/fixtures/codeagent_golden_scenarios.json `
  --output-dir build/golden `
  --min-coverage 0.80 `
  --require-p0 1.0
```

失败时会生成 Markdown Diff Report；任何真实外网访问都会使 Golden 失败。自然语言正文不被简单忽略：稳定断言与语义 Judge 共同保护业务事实、理由和披露质量。

## 切换边界

- 新任务固定写入 `runtime_version=dynamic-agent-v1`。
- 旧 `planner-executor-v1` 任务必须在迁移前排空；迁移只改变数据库默认值，不批量改写既有行。
- `20260716_0006` 将任务 query 存储列扩为 4000 字符，与 API 合约一致；降级到 300 字符前必须确认没有超长存量数据。
- Runtime 遇到旧版本会以 `unsupported_runtime_version` fail closed，不存在静默 fallback。
- 所有工具执行都以 `app/services/codeagent_mcp_client.py` 为边界；任何绕过 Gateway/MCP 的调用都属于发布阻断项。
