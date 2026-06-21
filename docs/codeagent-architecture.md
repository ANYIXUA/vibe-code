# CodeAgent 架构说明

CodeAgent 的目标是把大模型能力接入真实工程流程，而不是只返回一段聊天文本。系统围绕“任务持久化、证据检索、受控工具、风险复核、报告生成、运维可观测”组织。

## 分层结构

### API 网关层

FastAPI 暴露认证、会话、聊天、CodeAgent、健康检查和告警接口。除健康检查和指标外，核心业务接口都通过 JWT Bearer Token 保护。

### 状态持久化层

PostgreSQL 保存核心业务状态：

- `user_accounts`：用户、角色、密码哈希和启停状态。
- `chat_sessions`：会话归属和软删除状态。
- `chat_messages`：用户消息与助手回复。
- `codeagent_tasks`：异步任务状态、重试次数、计划、发现和最终报告。
- `codeagent_task_events`：异步任务的工作流事件时间线，包括节点阶段、事件序号、消息和原始 payload，用于刷新恢复、SSE 回放和事故复盘。
- `agent_tool_audit_logs`：工具调用审计，包括风险等级、输入摘要、输出摘要、耗时和状态。

### 异步执行层

CodeAgent 任务进入 Redis Streams 后由 Worker 消费。Worker 使用消费者组读取消息，执行成功后确认；失败时根据重试次数进入延迟重试或 DLQ。Redis ZSET 用于重试调度，避免失败任务立即反复执行。

### Agent 工作流层

LangGraph 编排 6 个节点：

1. `planner`：识别意图、风险等级和需要的工具链。
2. `retrieval`：检索代码、文档、API 资料和运维上下文。
3. `code_analyst`：基于 AST 代码索引补充符号、路由和调用关系证据。
4. `tool_executor`：自动执行低风险工具，规划或阻断中高风险工具。
5. `reviewer`：执行 Reflection 复核，检查证据、工具失败、SQL 风险和人工确认需求。
6. `writer`：生成带引用、风险和置信度的工程报告；Qwen 不可用时使用本地降级报告。

这条链路对应的英文检索别名是 `planner retrieval code_analyst tool_executor reviewer writer evidence`。本地 RAG 评测会用这些词保护工作流证据、reviewer 复核和 writer 报告生成说明不被清理掉。

### 检索与代码索引层

本地检索覆盖 `app/`、`alembic/`、`ops/`、`README.md` 和 `docs/`。检索结果包含路径、标题、分数、行号和 citation。代码索引使用 Python AST 提取函数、类、FastAPI route 和调用边，用于符号搜索和局部调用图。

仓库还提供离线 RAG 评测 baseline：`tests/fixtures/rag_eval_cases.json` 保存稳定评测样例，`python -m app.cli.evaluate_rag --top-k 5` 输出 hit@k、recall@k、MRR 和 citation hit rate。这个能力用于对比后续 embedding、向量库和 rerank 改造是否真的提升检索质量。

### 受控工具层

工具注册表统一定义：

- 工具名称和描述。
- 风险等级。
- 是否允许自动执行。
- 是否需要人工确认。
- 安全控制。
- 输入契约和输出契约。

当前工具包括代码检索、API 文档检索、符号检索、调用图、知识库检索、表结构检索、编码规范检索、错误码查询、日志查询、只读 SQL 和历史工单查询。

### SSE 进度层

异步队列任务会在 Worker 执行时把 workflow 事件写入 `codeagent_task_events`。`GET /api/v1/code-agent/tasks/{task_id}/events` 可以按任务回放历史事件，`GET /api/v1/code-agent/tasks/{task_id}/events/stream` 是当前生产入口的 SSE 进度流，可以先回放已有事件，再在任务未完成时继续 follow 新事件。后端推送的节点事件包括意图识别、上下文检索、代码分析、工具调用、风险复核和答案生成。这样用户刷新页面后仍能恢复时间线，运维也能在事故复盘时看到真实节点进度。

评测 query `SSE 进度流 意图识别 工具调用 风险复核` 对应的就是这组生产事件流。

英文评测 query `SSE progress events reviewer writer evidence` 对应同一组 SSE workflow events：`context_retrieved` 携带 evidence，`risk_reviewed` 对应 reviewer，`answer_generated` 对应 writer。

当前实现保留一条 canonical 任务时间线；如果后续需要区分每次重试的事件细节，可以在事件表增加 attempt 字段。

## ReAct + Reflection 设计

系统不是机械地执行固定步骤，而是先根据问题选择工具，再根据工具结果做二次复核。

- ReAct 体现在 planner 和 tool_executor：根据意图决定要检索什么、查哪个工具、哪些工具不能自动执行。
- Reflection 体现在 reviewer：对低置信结果、工具失败、SQL 风险和人工确认需求做二次判断。
- Writer 只消费 reviewer 复核后的 evidence、tool results 和 citation，不把未命中的上下文伪造成结论。

面试中可以这样讲：工程排障的不确定性很高，所以不能只做 plan_to_execute；我在工作流中加入 reviewer 节点，让系统在生成答案前先检查证据是否充分、工具是否失败、是否触碰高风险操作。

## 安全边界

- 生产模式启动时会检查默认密钥、默认数据库密码、默认告警 Token、默认演示账号和 Qwen 密钥策略。
- 只读 SQL 工具只允许单条 SELECT，阻断 DML/DDL、多语句和 SQL 注释。
- SQL 查询会自动追加 LIMIT，返回结果时对敏感字段脱敏。
- 中高风险工具会写入审计日志，高风险 SQL 执行必须显式 `human_confirmed=true`。
- Alertmanager Webhook 通过 Bearer Token 保护。

## 可观测性

Prometheus 指标覆盖：

- HTTP 请求次数和延迟。
- CodeAgent 任务状态。
- Redis Stream 长度、pending 数、重试调度数量和 DLQ 数量。
- 工具调用次数、状态、风险等级和耗时。
- Agent 节点耗时。
- 检索命中数和答案引用率。

这些指标让面试讲解从“我做了一个 Agent”升级为“我做了一个能被运维、能排障、能恢复的 Agent 服务”。
