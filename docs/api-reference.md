# CodeAgent API 参考

默认前缀为 `/api/v1`。除健康检查、登录和指标外，HTTP 接口均要求 `Authorization: Bearer <JWT>`；WebSocket 在连接建立后的第一条 JSON 消息中认证。服务端从账号记录恢复 tenant、role 和 permission tags，不接受客户端覆盖权限边界。

## 健康、认证与运行状态

- `GET /health`：进程健康检查。
- `GET /ready`：就绪检查；会重新读取 RBAC、SQL Tool 和 OpenCode policy。任一已加载策略文件丢失、无效或内容不稳定时返回 `503` 和 `POLICY_UNAVAILABLE`，不会沿用旧策略或作出放行决定。
- `POST /auth/login`：用户名/密码换取 JWT。
- `GET /auth/me`：返回当前账号、角色、tenant 和 permission tags。
- `GET /code-agent/runtime/status`：队列、恢复、DLQ 等运行状态。
- `GET /code-agent/llm/status`：模型网关状态。`attachment_model` 提供附件处理使用的服务商、模型、接收主机和 `model_config_version`。
- `GET /metrics`：Prometheus 指标（不使用 `/api/v1` 前缀）。

## 部署与安全运行时配置

生产 Compose 启动必须显式提供 `POSTGRES_PASSWORD`、`JWT_SECRET_KEY`、`ALERT_WEBHOOK_TOKEN`、`CODEAGENT_CONFIRMATION_SECRET`、`GRAFANA_ADMIN_USER` 和 `GRAFANA_ADMIN_PASSWORD`。模型执行还必须配置 `MODEL_API_KEY` 或 `QWEN_API_KEY`；启用只读 SQL 时，`READONLY_DATABASE_URL` 必须是独立 PostgreSQL 只读角色。示例文件中的空值不是可运行默认值。

为三个应用密钥分别生成独立随机值，写入未提交的 `.env` 或密钥管理系统：

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

`AUTH_BOOTSTRAP_ENABLED=false` 是默认值。只有需要首次创建本地账号时才显式设置为 `true`，同时提供 `AUTH_BOOTSTRAP_USERNAME` 与至少 16 位的 `AUTH_BOOTSTRAP_PASSWORD`；登录接口不会因缺少账号而创建用户。后续账号应通过 `python -m app.cli.create_user` 管理。

数据库连接池由 Runtime 在启动时显式创建，而不是由模块导入时创建。可按并发容量调整 `DB_POOL_SIZE`（默认 `5`）、`DB_MAX_OVERFLOW`（`10`）、`DB_POOL_TIMEOUT_SECONDS`（`30`）、`DB_POOL_RECYCLE_SECONDS`（`1800`）和 `DB_POOL_PRE_PING`（`true`）；API、Worker、迁移和 MCP 入口各自绑定并在退出时关闭自己的 Runtime 资源。`alembic.ini` 不保存数据库凭证，迁移入口只从经安全校验的运行时设置注入 DSN。

每个请求、Worker 消费循环和 MCP 入口都通过 `ContextVar` 调用 `bind_runtime` 绑定自己拥有的 RuntimeResources；退出作用域时必须 `reset` 到先前上下文。该绑定提供当前请求/消费的 settings、Session factory、Redis、模型网关和可选只读引擎，不跨请求共享，也不会在模块导入时创建。入口负责在自身生命周期结束时关闭它创建的资源；请求中间件只借用已启动的应用 Runtime 并在请求结束时 reset 绑定。

Worker 从 Redis Streams 恢复 pending/逾期任务并写入 DLQ。任务重试与状态冲突重试分别受 `CODEAGENT_MAX_RETRIES`、`CODEAGENT_RETRY_BACKOFF_SECONDS`、`STATE_TRANSITION_MAX_ATTEMPTS`、`STATE_TRANSITION_BACKOFF_INITIAL_SECONDS`、`STATE_TRANSITION_BACKOFF_MAX_SECONDS`、`STATE_TRANSITION_BACKOFF_MULTIPLIER`、`STATE_TRANSITION_BACKOFF_JITTER_RATIO` 约束；Worker 循环异常使用 `WORKER_ERROR_BACKOFF_INITIAL_SECONDS`、`WORKER_ERROR_BACKOFF_MAX_SECONDS`、`WORKER_ERROR_BACKOFF_MULTIPLIER`、`WORKER_ERROR_BACKOFF_JITTER_RATIO` 指数退避并在成功后复位。

WebSocket 事件流每次查询使用短生命周期数据库 Session，不持有连接级 Session。空轮询使用 `WEBSOCKET_POLL_INITIAL_SECONDS`、`WEBSOCKET_POLL_MAX_SECONDS`、`WEBSOCKET_POLL_MULTIPLIER`、`WEBSOCKET_POLL_JITTER_RATIO` 指数退避；有事件后复位，以免空闲连接长期占用连接池。迁移期间仍接受同名 `SSE_POLL_*` 旧环境变量，新的 `WEBSOCKET_POLL_*` 优先。

策略配置是授权边界：策略不可用时工具执行 fail closed，HTTP 边界返回 `POLICY_UNAVAILABLE`，`/ready` 不会报告 ready；恢复后必须由一次成功、稳定的策略读取重新建立可用状态。`/health` 仍报告进程与策略快照，部署自动化应以 `/ready` 的成功作为接流量条件。

## 创建动态 Agent 任务

`POST /code-agent/tasks`

`query` 最长 4000 字符。提交时至少提供非空问题或有效的 `file_id`。

```json
{
  "query": "定位 Index 构建失败并给出可验证修复",
  "agent": "general",
  "session_id": null,
  "context": {}
}
```

服务端行为：

- 新任务固定持久化为 `runtime_version=dynamic-agent-v1`。
- 任务与当前 tenant、user、role-derived Agent 权限和 permission tags 绑定。
- 返回后任务进入 Redis Streams；API 不在请求线程执行 Agent。
- 未配置模型时，生产配置校验失败；Runtime 不回退到固定 action。

## 上传附件与内容处理

`POST /code-agent/files` 接收 multipart 表单中的一个 `file`，限 20 MiB。成功返回 `201` 和 `file_id`、`filename`、`detected_type`、`size_bytes`、`expires_at`。上传后通过 `/tasks` 或 `/fork` 绑定附件。

```json
{
  "query": "有哪些违约条款？",
  "file_id": "<上传返回的文件 ID>"
}
```

Worker 先解析文件，提取带原文位置的片段。只上传文件时生成本地概览；同时发送处理要求时，将要求和相关片段交给部署配置的模型。附件可以是日志、长对话、普通文档或问题清单。模型按用户要求进行排障分析、梳理对话、总结、提取或问答，需要外部依据时可以使用已启用的 RAG 知识库。

附件和普通对话使用相同的部署模型配置，支持 Ollama 等 HTTP 服务地址，并遵循系统代理与 `NO_PROXY` 设置。模型端点仍须由部署配置指定，附件内容不能改变接收地址，HTTP 重定向不会被跟随。通用原理可以作为一般建议解释；具体产品参数、设备错误码等事实需要相应资料。

模型可搜索全部已解析片段，并按引用读取匹配内容和相邻片段。日志分析保留时间、请求标识及上下文；对话分析保留发言顺序与更正信息。每个任务最多提取 200,000 字符，模型请求上限为 4 次（包含重试）。解析截断会在处理记录中说明；模型只读取部分片段时，答复会标出阅读范围，`partial_result` 为 `true`。这些结果不能视为全文逐段审阅或完整日志统计。

任务详情通过 `attachment_result` 提供停止原因、部分结果标记、处理清单和来源。附件来源包含文件和位置，知识库来源包含引用，答复使用 `final_answer`。Compose 的 API 和 Worker 共享附件卷。原件及解析产物默认保留 24 小时。附件解析 Worker 需要支持 Landlock ABI 3 的 Linux 和 libseccomp。本地 Windows 测试可运行解析功能的测试路径。

模型调用失败时，`attachment_result.stop_reason` 保留具体错误码，`model_error` 包含错误码、HTTP 状态（如有）、尝试次数和可重试标记。答复也会显示错误码；Worker 日志记录任务 ID 和错误元数据，不记录模型凭据或附件正文。例如 `model_authentication` 表示鉴权失败，`model_transport_error` 表示连接失败，`model_bad_request` 表示接口拒绝请求格式。

## Fork 任务与共享 Sandbox

`POST /code-agent/tasks/{parent_task_id}/fork`

```json
{
  "query": "继续修复父任务发现的测试失败",
  "agent": null,
  "context": {}
}
```

`agent` 省略或为 `null` 时继承父任务。子任务使用当前运行时版本，继承父任务的 session、owner、tenant、permission tags 和内部 `sandbox_binding_id`。父任务及全部后代共享同一个 `/mnt/user-data` 工作区。父任务跨 owner/tenant、permission tags 漂移、软删除或 Agent 无权限时，服务端拒绝请求。

省略 `file_id` 时继承父任务的附件，传入新 ID 时替换，显式传入 `null` 时移除。

## 查询任务与事件

- `GET /code-agent/tasks` 列出当前用户和 tenant 的任务。`latest_per_session=true` 时，每个会话返回最新一项任务及会话标题。
- `GET /code-agent/tasks/{task_id}` 返回任务状态、结果及 `previous_turns`。创建子任务的响应也包含 `previous_turns`，按时间顺序返回当前分支的前文。
- `GET /code-agent/tasks/{task_id}/events?after_sequence=0&limit=200`：按 sequence 回放事件。
- `WS /code-agent/tasks/{task_id}/events/ws?after_sequence=0`：先回放再 follow 的 WebSocket。连接建立后第一帧必须发送 `{"type":"authenticate","token":"<JWT>"}`，token 不得放入 URL。

常见状态：

- `queued`：已入队或确认后重新入队。
- `running`：Worker 正在执行。
- `waiting_confirmation`：安全暂停，不计作失败，不进入 retry/DLQ。
- `completed`：Verifier 通过并已生成最终回答。
- `failed`：终态失败；详情见事件 `stop_reason`/`error`。

公开事件包括 `workflow_started`、`dynamic_loop_started`、`model_decision`、`tool_call_started`、`tool_policy_decided`、`tool_call_completed`、`checkpoint_saved`、`human_confirm_required`、`verification_failed/passed`、`answer_generated`、`completed/failed`。事件只含公开决策摘要和脱敏参数，不返回隐藏推理或密钥。

## 人工确认

当 WebSocket 收到 `human_confirm_required` 且任务为 `waiting_confirmation` 时调用：

`POST /code-agent/tasks/{task_id}/confirm`

```json
{
  "tool_call_id": "call-7",
  "decision": "approve",
  "confirmation_token": "<opaque one-time token>"
}
```

`decision` 只能是 `approve` 或 `reject`。成功响应：

```json
{
  "task_id": "...",
  "tool_call_id": "call-7",
  "status": "approved",
  "task_status": "queued"
}
```

安全语义：

- task owner、tenant 和 permission tags 必须与当前用户一致。
- tool call 必须仍处于 `waiting_confirmation`，token 必须匹配 Ledger 且未过期。
- token 只可消费一次；重复或并发提交返回 `409`，边界不匹配/无效 token 返回 `403`。
- `reject` 会把调用置为 `canceled` 并恢复任务，让 Runtime 形成安全终态；不会执行 MCP。
- token 属于私密传输字段，不应写日志、浏览器时间线或外部审计摘要。

## Agent 与 MCP 元数据

- `GET /code-agent/agents`：列出 `opencode.json` 中的 Agent Profile。
- `GET /code-agent/tools`：工具 schema、风险等级和治理元数据。
- Runtime 的所有工具执行统一经过 `ToolPolicyGateway -> app/services/codeagent_mcp_client.py`；这些元数据接口不是绕过 Gateway 的执行入口。

## 检索与代码索引辅助接口

- `POST /code-agent/retrieval/code`
- `POST /code-agent/retrieval/docs`
- `POST /code-agent/retrieval/api-docs`
- `POST /code-agent/retrieval/context`
- `GET /code-agent/code-index/summary`
- `GET /code-agent/code-index/api-routes`
- `POST /code-agent/code-index/symbols/search`
- `POST /code-agent/code-index/call-graph`

这些接口用于受认证的诊断和控制台能力。Agent Loop 内部调用同类能力时仍走 MCP/Gateway。

## 受控工具辅助接口

- `POST /code-agent/tools/error-code/query`
- `POST /code-agent/tools/logs/query`
- `POST /code-agent/tools/tickets/query`
- `POST /code-agent/tools/api-docs/query`
- `POST /code-agent/tools/readonly-sql/validate`
- `POST /code-agent/tools/readonly-sql/execute`

只读 SQL 使用 SQLGlot 的 PostgreSQL 方言解析单条 SELECT，检查各子句引用的表和列，并限制最外层 LIMIT。解析失败、字段来源不明确和不支持的查询语法会被拒绝。`READONLY_DATABASE_URL` 只接受 PostgreSQL DSN，生产环境必须使用独立只读角色。

## 典型错误

所有非 2xx JSON 响应只使用统一的 `error` 信封；此前顶层错误字段已废弃，不会重新出现。`trace_id` 同时出现在响应头 `X-Trace-ID` 中，两个值完全一致；排障时应记录该值，不要提交密码、JWT、Cookie 或确认 token。

```json
{
  "error": {
    "code": "TASK_NOT_FOUND",
    "message": "Task not found.",
    "trace_id": "a5c6a715-fdb2-4ab0-a5ef-46edfa789af8"
  }
}
```

请求校验失败时可额外返回安全的 `details` 数组，每项仅包含 `field`、`code` 和 `message`，不回显输入值。未处理异常固定返回 `INTERNAL_ERROR`，不会把异常文本、堆栈、SQL 或上游响应暴露给客户端。

WebSocket 接受连接后等待第一帧认证。成功后先发送 `ready`，持久化任务事件使用 `task_event` 信封，终态后发送 `stream_end` 并以 `1000` 关闭。认证失败发送 `error` 后以 `4401` 关闭，任务在当前 owner/tenant 边界不可见时以 `4404` 关闭；握手、查询或发送阶段的未处理异常只返回安全的 `INTERNAL_ERROR`，随后以 `1011` 关闭。业务终态仍使用事件负载内既有的 `completed` / `failed`，断线重连继续携带最后消费的 `after_sequence`。生产环境必须通过 TLS 使用 `wss://`；如在 API 前增加反向代理，需要允许 WebSocket Upgrade 并保持足够的空闲超时。

稳定错误码：

- `VALIDATION_ERROR`：请求参数不合法（通常为 `422`）。
- `AUTH_INVALID_CREDENTIALS` / `AUTH_UNAUTHORIZED` / `AUTH_FORBIDDEN`：登录失败、缺少有效认证或权限边界拒绝。
- `TASK_NOT_FOUND` / `NOT_FOUND`：任务或其他资源在当前 owner/tenant 边界内不可见。
- `TASK_STATE_CONFLICT`：确认已消费或状态不兼容（`409`）。
- `POLICY_UNAVAILABLE`：安全策略不可用并 fail closed。
- `DEPENDENCY_UNAVAILABLE`：数据库、Redis 等依赖暂不可用（`503`）。
- `RATE_LIMITED`：请求超过限额（`429`）。
- `HTTP_ERROR`：尚未分类的遗留 HTTP 错误；原始框架错误内容不会公开。
- `INTERNAL_ERROR`：未分类内部错误（`500`），应结合 `trace_id` 查询结构化日志。
- `attachment_not_found` 文件不存在或当前身份无权绑定（`404`）。
- `attachment_expired` 重新上传已过期的文件（`410`），或重试超时的上传（`408`）。
- `attachment_too_large` 文件超过 20 MiB（`413`）。
- `attachment_capacity_exceeded` 上传空间暂时不足（`429`），或存储目录配置错误（`503`）。
- `unsupported_file_type` 上传文件的类型不受支持（`415`）。
