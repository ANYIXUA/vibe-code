# CodeAgent API 参考

所有版本化接口使用 `/api/v1` 前缀。除健康检查外，业务接口默认要求 Bearer Token。

## 健康检查与指标

- `GET /api/v1/health`：服务存活探针。
- `GET /metrics`：Prometheus 指标。

## 认证

- `POST /api/v1/auth/login`
  - 输入：`username`、`password`
  - 输出：JWT access token。
- `GET /api/v1/auth/me`
  - 输出：当前用户、角色和认证状态。

## CodeAgent 任务

- `POST /api/v1/code-agent/tasks`
  - 创建并入队一个异步工程助手任务。
  - 可传 `agent` 指定 Agent Profile，例如 `debugger`、`reviewer`、`sql_analyst`；未传时使用 `general`。
  - 如果未传 `session_id`，系统会自动创建会话。
  - 返回任务、Agent Profile、意图识别结果和请求上下文。
- `GET /api/v1/code-agent/tasks/{task_id}`
  - 读取任务状态、计划、发现、最终答案、重试次数和错误信息。
- `GET /api/v1/code-agent/tasks/{task_id}/events`
  - 读取异步任务已持久化的工作流事件时间线。
  - 查询参数：`after_sequence`、`limit`。
  - 只允许读取当前用户自己的任务事件。
- `GET /api/v1/code-agent/tasks/{task_id}/events/stream`
  - 通过 SSE 回放指定异步任务的已持久化事件；任务未结束时会继续 follow 新事件。
  - 查询参数：`after_sequence`、`max_wait_seconds`。
  - 事件格式为命名 SSE 事件，`data` 行是 JSON payload。
- `POST /api/v1/code-agent/intent/preview`
  - 预览意图、实体、风险等级和需要的工具。
- `GET /api/v1/code-agent/tools`
  - 列出工具注册表，包括风险等级、自动执行策略、人工确认要求、输入契约和输出契约。
- `GET /api/v1/code-agent/agents`
  - 列出根目录 `opencode.json` 中定义的 Agent Profile、默认 Agent、全局 instructions 和 `codeagent-tools` MCP 服务配置。
  - CodeAgent 工作流中的 DeepResearch、代码索引和运行时工具调用统一通过该 MCP 服务执行。
  - 每个 Agent Profile 通过 `allow`、`ask`、`deny` 描述可用工具边界。
- `GET /api/v1/code-agent/llm/status`
  - 返回 Qwen 功能开关和 API Key 配置状态。

## 检索与代码索引

- `POST /api/v1/code-agent/retrieval/code`：检索仓库代码片段。
- `POST /api/v1/code-agent/retrieval/docs`：检索本地工程文档。
- `POST /api/v1/code-agent/retrieval/api-docs`：检索 API 参考资料。
- `POST /api/v1/code-agent/retrieval/context`：根据意图混合检索代码和文档上下文。
- `POST /api/v1/code-agent/retrieval/cache/clear`：清理检索缓存和代码索引缓存。
- `GET /api/v1/code-agent/code-index/summary`：汇总代码文件、符号、路由和调用边数量。
- `GET /api/v1/code-agent/code-index/api-routes`：列出 AST 发现的 API 路由。
- `POST /api/v1/code-agent/code-index/symbols/search`：搜索函数、类和路由处理器。
- `POST /api/v1/code-agent/code-index/call-graph`：构建局部调用图。

## 受控工具

- `POST /api/v1/code-agent/tools/error-code/query`
  - 低风险，查询错误码解释和建议。
- `POST /api/v1/code-agent/tools/logs/query`
  - 中风险，查询日志样例，写入审计。
- `POST /api/v1/code-agent/tools/tickets/query`
  - 中风险，查询历史工单样例，写入审计。
- `POST /api/v1/code-agent/tools/api-docs/query`
  - 低风险，查询 API 文档引用。
- `POST /api/v1/code-agent/tools/readonly-sql/validate`
  - 高风险前置校验，只验证不执行。
- `POST /api/v1/code-agent/tools/readonly-sql/execute`
  - 高风险执行接口，必须传 `human_confirmed=true`。

只读 SQL 策略：

- 只允许 SELECT。
- 只允许单条语句。
- 阻断 DML/DDL/Admin 关键字。
- 阻断 SQL 注释。
- 自动追加 LIMIT。
- 对敏感字段脱敏。
- 写入工具审计日志。

## 告警

- `POST /api/v1/alerts/webhook`：接收 Alertmanager Webhook。
- `GET /api/v1/alerts/deliveries/latest`：列出最新告警投递记录。
- `POST /api/v1/alerts/deliveries/{entry_id}/ack`：记录告警确认信息。
