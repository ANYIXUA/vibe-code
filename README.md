# CodeAgent 混合 Agent Runtime

CodeAgent 是一个本地优先、策略先行的研发智能助手后端。当前生产执行路径只有 `dynamic-agent-v1`：模型在受限轮次内动态选择工具，但每一次调用都必须经过 `ToolPolicyGateway`、持久化 `ToolCallLedger`、异步 `AuditOutbox` 和 MCP 边界；写文件、应用补丁、运行测试或构建还必须进入隔离 Sandbox。旧的固定 Planner/Executor 工作流已移除，历史任务不会被静默改写或回退执行。

## 核心能力

- 动态 Agent Loop：原生工具调用或文本答复被规范为 `call_tool` / `finish` 决策。默认软阈值 8 轮，有新增工具证据时每次延长 4 轮，最多 24 轮（含答复）；连续 3 次没有新增证据则提前收尾。收尾轮不再提供新工具，仍须通过证据验证器。单任务默认 250000 Token 配额在发送前预占并持久化，重启、模型重试及 MCP 内部模型调用共用配额；费用限额须另配置真实价格后启用。
- 独立 ContextBuilder：每轮从 Runtime 状态生成临时推理上下文，保留任务目标、引用形式的历史摘要、近期对话和相关工具结果；按完整工具调用与结果组选择，校验角色、调用 ID 和 JSON 参数。`CODEAGENT_AGENT_CONTEXT_BUDGET_TOKENS` 使用含消息字段和工具参数的 UTF-8 字节及协议开销保守估算；完整系统指令、任务和预算通知放不下时以 `context_budget_exceeded` 停止，协议无效时以 `invalid_context` 停止。提供方完整请求及输出仍由模型治理层计费限额约束。PostgreSQL 的事件、工具账本和检查点保存完整执行记录（沿用敏感信息脱敏），上下文省略或压缩不删除审计记录，也不替代恢复状态。
- 用户实体记忆：按租户和用户保存提问中明确出现的客户名、项目名，跨会话按名称或历史指代召回，保留来源任务和提及时间。每用户最多 200 条、每次最多召回 5 条；新名称经一次结构化提取和原文校验，最多 512 输出 Token、5 秒，共享任务模型预算。记忆以引用数据占用剩余上下文预算，模糊指代提示先确认，业务事实仍须工具验证；恢复复用原快照。使用前需执行 `alembic upgrade head`，新增表为 `codeagent_user_entity_memories`。
- Agent Loop 评测：`config/agent_loop_eval.json` 固定 8 个问答、排障、代码分析和恢复任务及三档预算；运行 `python -m app.cli.evaluate_agent_loop --output-dir build/loop-control` 做离线链路重放，增加 `--live` 使用已配置的 Qwen-Plus 日期快照，增加 `--repeats 3` 做重复对比。每次使用新输出目录，保存条件清单、逐任务结果和整体/分类指标。完成率由 Verifier 核对结构化结论与真实读取的来源；Token Cost 使用提供方真实用量（未知记 null），不是字符数或预占量。报告给出按类型的探索性 Pareto 候选与预算建议，不自动修改生产配置。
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
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
# 分别运行三次，为 JWT_SECRET_KEY、ALERT_WEBHOOK_TOKEN 和
# CODEAGENT_CONFIRMATION_SECRET 生成独立随机值，并手动写入 .env。
python -c "import secrets; print(secrets.token_urlsafe(48))"
# 同时为 POSTGRES_PASSWORD 与 Grafana 管理账号设置独立强凭证。
docker compose up --build
```

已有 `.env` 不要用示例覆盖。`docker compose --env-file .env.production up --build` 可显式选择生产配置文件；先从 `.env.production.example` 复制并填写真实凭证及服务地址。

API 和 Worker 共用 Compose 环境映射，MCP 子进程继承其环境。配置示例中的应用参数均会传入容器；旧 `SSE_POLL_*` 仅在对应 `WEBSOCKET_POLL_*` 未设置时使用。`DATABASE_URL`、`READONLY_DATABASE_URL` 同样优先于各自的 `*_OVERRIDE` 别名。显式数据库 DSN 必须使用容器可达的地址，不能直接照搬宿主机的 `127.0.0.1`。

API 启动时先执行 Alembic 迁移，Worker 等待 API 健康后才启动。PostgreSQL 结构由迁移管理，Worker 和创建用户 CLI 仅在开发 SQLite 环境自动初始化表。模型调用账本使用 `codeagent_model_calls`、`codeagent_model_quota_buckets`，可以与其他模块的通用模型表共存。

`API_PORT` 是宿主机访问端口，默认 `8000`。`POSTGRES_PORT`、`REDIS_PORT` 在 Compose 中只决定宿主机端口映射，API/Worker 始终连接 `postgres:5432`、`redis:6379`。标准 Compose 以 `local` provider 读取镜像内 `/app`，默认关闭写入和命令执行。生产示例使用相同的只读模式；自定义工作区必须另行挂载到容器内同一位置。

需要容器热更新时运行：

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

开发覆盖仅固定 `/app` 工作区、local provider 和关闭修改/执行工具；资源限额、空闲回收及传输大小继续读取 `.env`。

使用本机 Conda dev 环境运行后端：

```powershell
conda activate dev
python -c "import sys; print(sys.executable)"
python -m pip install -r requirements-dev.txt
# 先确保 PostgreSQL / Redis 已运行；本机连接使用 127.0.0.1 和实际映射端口。
python -m alembic upgrade head
$apiPort = python -c "import os; from dotenv import dotenv_values; print(os.environ.get('API_PORT') or dotenv_values('.env').get('API_PORT') or '8000')"
python -m uvicorn app.main:app --host 127.0.0.1 --port $apiPort --reload
```

另开一个终端，激活 `dev` 并在项目根目录运行 `python -m app.workers.codeagent_worker`。本机已确认的解释器是 `D:\anaconda3\envs\dev\python.exe`；也可直接使用它执行以上命令，不需要激活或重建项目旧 `.venv`。

仓库和示例文件不会提供可运行的密钥、数据库密码或登录账号。首次启动前必须填写上述必填值；生产 Compose 还要求 `GRAFANA_ADMIN_USER`、`GRAFANA_ADMIN_PASSWORD`，以及 `MODEL_API_KEY` 或 `QWEN_API_KEY`。如需创建初始登录用户，显式设置 `AUTH_BOOTSTRAP_ENABLED=true`、`AUTH_BOOTSTRAP_USERNAME` 和至少 16 位的 `AUTH_BOOTSTRAP_PASSWORD`。默认关闭 bootstrap，登录接口永远不会隐式创建账户；也可以使用 `python -m app.cli.create_user` 创建用户。

部署前把密钥写入本机 `.env` 或密钥管理系统，绝不提交到仓库。分别运行三次下列命令，为 JWT、告警 webhook 与确认 token 生成互不复用的值：

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

运行时由入口显式创建并关闭数据库池、Redis 和模型网关；不允许模块导入时建立全局连接。`ContextVar` 通过 `bind_runtime` 为每个请求、Worker 消费循环和 MCP 入口绑定当前 RuntimeResources，并在退出时 `reset` 到先前上下文：请求只借用已启动的应用资源，入口只关闭自己创建的资源，不能把连接或设置泄漏给下一请求。数据库池容量可通过 `DB_POOL_SIZE`、`DB_MAX_OVERFLOW`、`DB_POOL_TIMEOUT_SECONDS`、`DB_POOL_RECYCLE_SECONDS` 和 `DB_POOL_PRE_PING` 调整。Worker 的任务与循环退避、WebSocket 事件查询的短轮询退避、状态冲突重试分别使用 `CODEAGENT_*`、`WORKER_ERROR_BACKOFF_*`、`WEBSOCKET_POLL_*` 和 `STATE_TRANSITION_*` 环境变量；旧的 `SSE_POLL_*` 名称仅作为迁移期兼容别名。完整含义见 [API 参考](docs/api-reference.md)。Alembic 迁移从经验证设置注入 DSN，`alembic.ini` 不含可执行数据库默认值或凭证。

发布编排应先等待 `GET /api/v1/ready` 成功：它会验证策略文件仍可稳定读取。策略丢失、无效或读取不稳定时，工具授权与 readiness 都 fail closed，API 返回 `POLICY_UNAVAILABLE`；仅 `GET /api/v1/health` 可用于查看进程与策略快照，不能替代接流量门禁。

常用入口：

以下使用默认端口；配置了 `API_PORT=18001` 时，将 URL 中的 `8000` 替换为 `18001`。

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

前端开发可在 `frontend/console` 运行 `npm.cmd run dev`。Vite 从仓库根目录的 `.env` 读取 `API_PORT`，进程环境中的同名变量优先，未设置时使用 `8000`；HTTP、WebSocket 和 `/metrics` 均代理到该端口。后端密钥不会注入前端环境或打包产物。

## 测试与准入

完整后端测试：

```powershell
python -m compileall app tests alembic
python -m pytest -q
```

配置回归可单独运行 `python -m pytest tests/test_compose_config.py -q`，需要 Docker Compose CLI，无需启动 Docker 引擎。测试使用独立测试凭证，不读取本机 `.env`；CI 强制执行标准、开发和生产示例的配置检查。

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
