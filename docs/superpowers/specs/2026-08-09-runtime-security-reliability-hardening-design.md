# Runtime 安全与可靠性加固设计

日期：2026-08-09
分支：`codex/runtime-hardening`

## 目标

在不改变 CodeAgent 工具层与既有任务/SSE 业务语义的前提下，完成以下运行时加固：

1. 移除硬编码 JWT 密钥、默认管理员凭证和其他安全敏感默认值。
2. 用 `ContextVar` 绑定运行时资源，移除配置、数据库和 Redis 的模块级单例。
3. 为边界异常添加可检索、脱敏的结构化日志。
4. 策略文件缺失时记录告警并 fail-closed，不再静默回退到内置策略。
5. 为可恢复的状态转换竞争加入有界指数退避重试。
6. 用聚合查询消除状态计数的整表传输，并以查询数回归测试防止列表接口出现 N+1。
7. 将数据库连接池参数显式配置化，并按 SQLite/服务端数据库区分处理。
8. Worker 主循环异常后使用有界指数退避，而不是固定等待一秒。
9. SSE 空轮询使用可配置的指数退避，在出现事件时立即复位。
10. 统一所有 HTTP 错误为一个不兼容旧 `detail` 字段的新错误信封。

## 约束与非目标

- 不保留旧 `{"detail": ...}` 响应。前端控制台与 API 文档在同一变更中切换到新信封。
- 不记录任何密钥、密码、JWT、Cookie、授权头或连接串中的密码。
- 不把数据库连接池做成每请求/每任务各一份；资源池是进程生命周期资源，`ContextVar` 只负责当前执行上下文的绑定。
- 不为尚未被响应序列化的 ORM 关系强行引入 eager loading。当前任务列表没有可复现的经典 N+1；实际问题是状态统计把所有任务行拉回 Python 计数。
- 不改变现有 SSE 的 `after_sequence` 恢复语义、终态事件语义或任务授权边界。
- 不包含密钥轮换服务、外部机密管理系统接入、Redis Stream 架构迁移或数据库分库。

## 总体架构

### 显式运行时资源与 ContextVar

新增不可变的 `RuntimeResources`，集中持有已验证的 `Settings`、主数据库 `Engine`/`sessionmaker`、只读工具数据库引擎（如启用）和 Redis 客户端工厂。资源只能由明确的进程入口创建：FastAPI lifespan、Worker bootstrap 和 CLI context manager。

```text
process bootstrap
  -> load + validate settings
  -> create RuntimeResources
  -> app.state.runtime / worker local variable

request middleware or worker job
  -> bind_runtime(resources)          # ContextVar.set
  -> route/service/tool execution
  -> get_runtime()                    # only resolves, never constructs
  -> ContextVar.reset

process shutdown
  -> close Redis and dispose engines
```

`get_runtime()` 在没有绑定上下文时抛出明确的启动/使用错误，而不是隐式创建资源。路由、Worker 和 CLI 的测试可以注入临时 `RuntimeResources`；纯业务函数优先接收显式 session/dependency。移除 `get_settings()` 的 `lru_cache`、模块导入时的 `engine`/`SessionLocal`、Redis `lru_cache`，以及工具运行时的私有全局引擎缓存。

FastAPI 把进程资源保存在 `app.state`，每个请求中间件绑定 `ContextVar`；Worker 则在每个消息处理边界绑定并复位。这让 fork 的异步子任务继承父任务的 context 语义，但不会让不同请求共享请求级可变状态。

### 启动安全校验

`Settings` 不再定义任何真实可运行的安全默认值。启动入口调用 `validate_runtime_security()`，在启动 API 或 Worker 前聚合报出缺失项：

- `JWT_SECRET_KEY`：必填、至少 32 个字符，并拒绝占位符与历史默认值。
- `CODEAGENT_CONFIRMATION_SECRET`：启用确认能力时必填、至少 32 个字符。
- `ALERT_WEBHOOK_TOKEN`：启用告警 Webhook 时必填、至少 32 个字符。
- 服务端数据库凭证：非 SQLite 数据库必须来自显式连接串/环境变量，且 Compose 不提供密码回退。
- 演示用户：默认关闭。只有 `AUTH_BOOTSTRAP_ENABLED=true` 时才创建，且 `AUTH_BOOTSTRAP_USERNAME` 与强密码 `AUTH_BOOTSTRAP_PASSWORD` 都必须显式提供。

`.env.example` 与生产示例仅保留空值、变量说明和安全生成指令，不包含可用密钥或 `admin/admin123456`。`docker-compose.yml` 对启用的敏感变量使用 Compose required-variable 语法，Grafana 管理员也取消 `admin` 默认值。校验错误只列变量名与修复说明，绝不回显值。

## 统一 HTTP 错误契约

所有非 2xx HTTP 响应（包括认证、授权、领域错误、请求校验、策略不可用、数据库暂不可用和未处理异常）采用唯一 JSON 形状：

```json
{
  "error": {
    "code": "TASK_NOT_FOUND",
    "message": "Task not found.",
    "trace_id": "01J...",
    "details": [
      {"field": "body.name", "code": "string_too_short", "message": "..."}
    ]
  }
}
```

- `code` 是稳定、面向程序的全大写下划线标识；`message` 是对用户安全且可展示的简短说明。
- `trace_id` 始终存在，也通过 `X-Trace-ID` 响应头返回。
- `details` 仅在请求校验或明确可公开的领域字段错误中存在；不得包含堆栈、SQL、内部路径、凭证或上游原始响应。
- 内部未处理异常固定映射为 `INTERNAL_ERROR` / 500，客户端不获得异常文本；服务器记录带 trace id 的异常日志。
- 认证失败保留 `WWW-Authenticate` 头；限流/冲突等必要的 HTTP 语义保留对应状态码和标准头。

新增 `ApiError`（状态码、错误码、公开消息、可选安全 details/headers）和 FastAPI handlers，统一处理 `ApiError`、遗留 `HTTPException`、`RequestValidationError`、已分类基础设施异常和最后的 `Exception`。旧 `HTTPException` 会在 handler 中适配为新信封，但不会产生 `detail` 字段。前端 API client 只读取 `error.code` 与 `error.message`。

初始错误码至少覆盖：`VALIDATION_ERROR`、`AUTH_INVALID_CREDENTIALS`、`AUTH_UNAUTHORIZED`、`AUTH_FORBIDDEN`、`TASK_NOT_FOUND`、`TASK_STATE_CONFLICT`、`POLICY_UNAVAILABLE`、`DEPENDENCY_UNAVAILABLE`、`RATE_LIMITED` 与 `INTERNAL_ERROR`。路由和服务中现有裸字符串 `HTTPException` 将替换为相应领域错误。

## 结构化日志与策略可用性

日志格式增加固定字段：`event`、`component`、`trace_id`、`task_id`、`user_id`（如已知）、`error_code`、`exception_type`、`attempt`、`retry_delay_ms` 和安全的 operation 元数据。提供集中式日志辅助函数和递归敏感键脱敏（如 `password`、`secret`、`token`、`authorization`、`cookie`、`database_url`）；调用点不能直接将 request body 或异常上下文无筛选写入 `extra`。

策略加载器（OpenCode profile、SQL tool policy、RBAC）变为统一的 `PolicyAvailability` 路径：

1. 首次发现策略文件不存在、不可读或格式无效时，记录 `policy_file_missing` / `policy_file_invalid` 结构化 warning。
2. 通过文件版本/最后修改时间和限频避免每个请求重复告警。
3. 调用策略的安全决策返回/抛出 `POLICY_UNAVAILABLE`；工具执行、权限判定和 agent profile 选择均 fail-closed。
4. API 保持存活，但 readiness 明确反映策略不可用，方便部署系统告警。

删除运行时内置默认策略回退。测试 fixture 显式提供最小安全策略文件，不以产品默认值掩盖缺文件问题。

## 状态转换与退避

`codeagent_tasks` 新增非空 `state_version`。所有改变状态的持久化操作使用 compare-and-swap：

```text
UPDATE codeagent_tasks
SET status = :target, state_version = state_version + 1, ...
WHERE id = :id
  AND state_version = :observed_version
  AND status IN (:allowed_previous_states)
```

工具调用状态转换使用同样的“读取当前状态 -> 条件更新”语义。冲突后在新事务中重新读取：

- 若目标状态已由并发执行者写入，视为幂等成功。
- 若状态已是不可兼容终态，返回明确的 `TASK_STATE_CONFLICT`，不重试。
- 仅仍可能成功的 CAS 冲突重试，最多 `STATE_TRANSITION_MAX_ATTEMPTS` 次。

退避为 `min(max_delay, base_delay * 2^(attempt-1))` 加有界随机抖动。时钟、睡眠和随机源从小型策略对象注入，避免测试依赖真实等待。每次冲突和最终耗尽均记录带 attempt/delay 的结构化日志；成功后的重试次数也可观测。

对应 Alembic 迁移在既有任务状态上以 `0` 回填 `state_version`，并确保模型、SQLite 测试建表和迁移升级路径一致。

## 查询与连接池

状态计数改为单条 `GROUP BY status` 聚合查询，数据库返回计数而不是完整任务行。任务列表保持只选择其响应实际需要的标量列；新增 SQL statement-count 测试证明：

- 单页任务列表不随任务条数增加 SELECT 数量；
- 状态计数为一条聚合 SQL；
- 未来若响应引用关系，必须显式 `selectinload`/投影后才允许访问。

新增显式配置：`DB_POOL_SIZE`、`DB_MAX_OVERFLOW`、`DB_POOL_TIMEOUT_SECONDS`、`DB_POOL_RECYCLE_SECONDS` 和 `DB_POOL_PRE_PING`。服务端数据库使用 QueuePool 参数；SQLite 根据内存/文件模式采用安全的 SQLite pool 策略，并忽略不适用的 QueuePool 选项。只读工具引擎纳入 `RuntimeResources`，使用独立的显式 pool 配置或复用经验证的安全配置，不能再由隐式缓存创建。

启动日志只记录 pool 数量、超时、recycle 和 driver，不记录 URL 或密码。

## Worker 与 SSE 退避

Worker 保留任务级重试策略，并把主循环异常重试改为连续失败计数的指数退避：`WORKER_ERROR_BACKOFF_INITIAL_SECONDS`、`WORKER_ERROR_BACKOFF_MAX_SECONDS`、乘数与抖动均可配置。成功完成一次轮询后失败计数复位；进程退出、取消与显式 shutdown 不被吞掉。日志记录 `worker_loop_error`、连续失败次数和实际延迟。

SSE 改为异步生成器并保持每次读操作使用短生命周期 Session。无新事件时，按 `SSE_POLL_INITIAL_SECONDS`、`SSE_POLL_MAX_SECONDS`、`SSE_POLL_MULTIPLIER` 进行有界指数退避；收到任一事件后立即恢复初始间隔。连接取消会立刻结束，不留下 sleep/Session；仍按 `after_sequence` 重放。心跳注释可在退避期间按既有代理超时要求发送，但不改变业务事件序号。

## 实施顺序

1. 建立 `RuntimeResources`、context binding、显式数据库/Redis 资源生命周期与 pool 配置，并为 bootstrap 写失败测试。
2. 移除安全默认值、调整 Compose/示例与可控 demo bootstrap，补启动安全测试。
3. 建立错误模型、handler、OpenAPI/前端 client 切换和错误契约测试。
4. 引入结构化安全日志与策略可用性层，移除三类策略的回退。
5. 增加任务 `state_version` 迁移，实现可注入退避的 CAS transition 并覆盖幂等/耗尽分支。
6. 将状态统计改为聚合，添加 query-count 回归测试。
7. 实现 Worker 与 SSE 退避、取消和复位测试。
8. 运行迁移、后端全量、控制台构建、Compose 配置检查与针对性运行时 smoke tests。

每一步遵循 RED-GREEN-REFACTOR：先增加能在当前实现失败的测试，再最小化实现，最后整理重复逻辑。高风险改动按小提交组织，确保任何回归都可定位。

## 验收标准

- 未设置任何必需密钥、或设置历史/占位符密钥时，API/Worker 在开始监听前失败，错误不泄密。
- 所有入口和相关服务在没有绑定 runtime context 时明确失败；请求、Worker job 和异步子任务正确继承绑定资源。
- 所有 4xx/5xx 响应严格遵守 `error` 信封，绝不出现顶层 `detail`；trace id 在 body 和 header 一致。
- 策略缺失只告警并阻断敏感执行，不加载默认 allow/agent 配置；readiness 可见该状态。
- 并发同一状态转换不会产生非法状态或未处理异常；暂态冲突按上限退避，幂等重复成功。
- 状态统计单次聚合，列表 SQL 数量不随行数线性增加。
- PostgreSQL/等服务端 pool 参数可见且被 engine 使用；SQLite 测试兼容。
- Worker 异常和 SSE 空闲轮询分别指数退避、封顶、重置，连接取消无资源泄漏。
- 定向测试、完整 Python 测试、Alembic upgrade/downgrade smoke test、`docker compose config --quiet` 和前端 `npm.cmd run build` 均通过。

## 兼容性与发布

这是一次有意的 API 破坏性变更：所有消费者必须在同一发布窗口改为读取 `error` 信封。发布说明列出错误码表和迁移示例。部署前必须提供所有要求的环境变量和真实策略文件；否则 readiness 失败或敏感能力被安全阻断。先在预发布环境验证迁移、池容量和错误信封，再合并/发布。
