# Dify 主链路任务流迁移方案

日期：2026-07-02
分支：`dify-taskflow-plan`

## 目标

把 `vibe-code` 和 `D:\AgentAIProgect\RAG` 的主要用户链路整理成 Dify 可编排的任务流。Dify 作为上层入口和流程编排层，现有 Python 服务继续负责真实执行、权限、审计、队列和知识检索。

本方案只保存迁移设计，不修改现有业务代码。

## 当前系统边界

`vibe-code` 负责工程任务控制面：

- 用户登录和 RBAC。
- `POST /api/v1/code-agent/tasks` 创建 CodeAgent 异步任务。
- PostgreSQL 保存 session、message、task、task event、tool audit。
- Redis Streams 只保存轻量 `task_id`，worker 从数据库读取完整上下文。
- worker 执行 `planner -> retrieval -> code_analyst -> tool_executor -> reviewer -> writer`。
- `/api/v1/code-agent/tasks/{task_id}/events/stream` 给控制台推送进度。
- readonly SQL、日志查询、ticket 查询等工具仍由后端做权限和审计。

`RAG` 负责知识检索和问答能力：

- `/query` 和 `/query/stream` 提供在线问答。
- pgvector、BM25/hybrid、rerank、错误码精确匹配由 RAG 内部管理。
- Redis conversation memory、answer override、feedback hot cache、promotion flow 属于 RAG 内部能力。
- `tenant_id` 和 `permission_tags` 在检索前过滤，不能只依赖 Dify 前端参数。

Dify 负责：

- 用户入口、任务流编排、分支判断、LLM 节点、External Knowledge、Custom Tool/OpenAPI 工具调用。
- 不直接接管 Redis Streams、worker、RBAC、审计日志或向量库生命周期。

## 推荐 Dify 应用拆分

### 1. 工程助手 Chatflow

用途：用户自然语言入口，判断问题属于通用回答、知识问答，还是需要创建 CodeAgent 任务。

任务流：

1. `Start`
   - 输入：`query`、`user_id`、`tenant_id`、`permission_tags`、`session_id`。
   - `tenant_id` 和 `permission_tags` 可由后端网关注入，不能只信任用户填写。
2. `Parameter Extractor`
   - 提取 `request_type`：
     - `general_answer`
     - `knowledge_qa`
     - `codeagent_task`
     - `task_status`
   - 提取 `agent`、`task_id`、`top_k` 等可选字段。
3. `IF/ELSE`
   - `general_answer`：直接走 LLM 节点，禁止声明已经检索项目代码。
   - `knowledge_qa`：走 Dify External Knowledge，调用 RAG 检索。
   - `codeagent_task`：走 vibe-code Custom Tool 创建任务。
   - `task_status`：走 vibe-code Custom Tool 查询任务状态和事件。
4. `Knowledge Retrieval`
   - 连接 RAG 的 Dify External Knowledge Base。
   - 使用 RAG 返回的 chunks 作为 LLM 上下文。
5. `LLM Answer`
   - 知识问答要求带来源说明。
   - 通用概念问题只能输出通用解释，不能伪造项目证据。
6. `Tool: create_codeagent_task`
   - 调用 `POST /api/v1/code-agent/tasks`。
   - 返回 `task_id`、初始状态、控制台链接。
7. `Tool: get_codeagent_task`
   - 调用 `GET /api/v1/code-agent/tasks/{task_id}`。
   - 返回最终报告或当前状态。
8. `Tool: list_codeagent_task_events`
   - 调用 `GET /api/v1/code-agent/tasks/{task_id}/events`。
   - 用于 Dify 内展示过程摘要。
9. `Template Output`
   - 如果是异步任务，输出正式文本：
     - 任务已创建。
     - 当前状态。
     - `task_id`。
     - 控制台链接。
   - 不把内部 JSON、raw payload、调试字段直接展示给客户。

### 2. CodeAgent 长任务 Workflow

用途：把“提交工程任务”做成稳定的一次性工作流，适合从 Dify Web、API 或其他系统调用。

任务流：

1. `Start`
   - 输入：`query`、`agent`、`user_id`、`tenant_id`、`permission_tags`、`session_id`。
2. `Input Guard`
   - 校验 query 非空。
   - 限制长度。
   - 标准化 agent。
3. `Tool: create_codeagent_task`
   - 后端真实创建 session/task/message。
   - 后端入 Redis Stream。
4. `Tool: get_codeagent_task`
   - 读取任务初始状态。
5. `Optional Polling`
   - 第一版不在 Dify 内长时间等待。
   - 返回任务链接，让用户去 `/console` 查看实时进度。
   - 后续可增加短轮询，但不替代 SSE 控制台。
6. `Output`
   - 输出 `task_id`、状态、控制台链接、下一步说明。

### 3. RAG 知识检索 Workflow

用途：当用户只需要知识问答，不需要创建 CodeAgent 任务时，直接使用 RAG。

任务流：

1. `Start`
   - 输入：`query`、`tenant_id`、`permission_tags`、`session_id`、`top_k`。
2. `External Knowledge`
   - Dify 调 RAG 的 `/retrieval` 适配接口。
3. `LLM Answer`
   - 仅基于 retrieved records 生成。
4. `Output`
   - 输出答案、来源标题、必要时输出“未召回到足够证据”。

## 需要新增的适配层

### RAG: Dify External Knowledge API

新增接口：

```http
POST /retrieval
Authorization: Bearer <DIFY_EXTERNAL_KNOWLEDGE_API_KEY>
Content-Type: application/json
```

请求字段：

```json
{
  "knowledge_id": "ops-rag",
  "query": "用户问题",
  "retrieval_setting": {
    "top_k": 5,
    "score_threshold": 0.5
  },
  "metadata_condition": {
    "logical_operator": "and",
    "conditions": []
  }
}
```

响应字段：

```json
{
  "records": [
    {
      "content": "chunk text",
      "score": 0.92,
      "title": "source title",
      "metadata": {
        "source": "path-or-document-id",
        "tenant_id": "default",
        "permission_tags": "public",
        "chunk_id": "chunk-id"
      }
    }
  ]
}
```

实现要求：

- 复用 RAG 当前检索链路，优先做 retrieval-only，不让 `/query` 先生成一次答案。
- `metadata` 必须是对象，不能返回 `null`。
- `tenant_id`、`permission_tags` 必须在 RAG 后端强制过滤。
- 非授权返回 401。
- 知识库不存在返回结构化错误。
- 无结果时返回 HTTP 200 和 `{"records": []}`。

### vibe-code: Dify Custom Tool / OpenAPI

第一版只暴露最小工具集：

```http
POST /api/v1/auth/login
POST /api/v1/code-agent/tasks
GET /api/v1/code-agent/tasks/{task_id}
GET /api/v1/code-agent/tasks/{task_id}/events
GET /api/v1/code-agent/runtime/status
```

工具设计：

- `create_codeagent_task`
  - 输入：`query`、`agent`、`session_id`、`context`。
  - 输出：`task_id`、`status`、`agent`、`intent`、`console_url`。
- `get_codeagent_task`
  - 输入：`task_id`。
  - 输出：任务状态、最终报告、更新时间。
- `list_codeagent_task_events`
  - 输入：`task_id`、`after_sequence`、`limit`。
  - 输出：过程事件摘要。
- `get_codeagent_runtime_status`
  - 输入：无或最小查询字段。
  - 输出：队列、pending、DLQ、用户任务状态统计。

认证要求：

- Dify 不应把 vibe-code 的登录凭据暴露给浏览器。
- 推荐用一个后端网关或 Dify 服务端 Secret 管理访问 token。
- 后端仍按 RBAC 判断 agent 和 tool 权限。

## 主链路决策表

| 用户意图 | Dify 路径 | 后端能力 | 输出 |
| --- | --- | --- | --- |
| “404 是什么意思” | `general_answer` | Dify LLM 或 vibe-code direct answer | 通用解释 |
| “我们项目里 404 为什么会发生” | `codeagent_task` 或 `knowledge_qa` | vibe-code DeepResearch / RAG evidence | 带证据的工程回答 |
| “查一下某个模块怎么接 RAG” | `knowledge_qa` | RAG External Knowledge | 带来源的知识回答 |
| “帮我分析这个线上问题” | `codeagent_task` | Redis Stream + worker | task_id + 控制台链接 |
| “这个任务跑到哪了” | `task_status` | task/events API | 状态和事件摘要 |

## 错误处理

- RAG `/retrieval` 无结果：返回空 `records`，Dify 输出“未召回到足够证据”。
- RAG 鉴权失败：返回 401，Dify 输出“知识服务鉴权失败，请联系管理员”。
- vibe-code 创建任务失败：Dify 输出任务未创建，附失败原因摘要，不暴露堆栈。
- vibe-code task 不存在：输出 “任务不存在或当前用户无权限访问”。
- worker 失败：读取 task status 和 events，输出失败阶段、可见错误摘要和下一步处理建议。

## 分阶段落地

### Phase 1: 保存方案和任务流设计

- 新分支保存本方案。
- 不修改现有业务代码。
- 明确 Dify 应用、RAG 适配、vibe-code 工具边界。

### Phase 2: RAG External Knowledge 适配

- 在 RAG 项目新增 `/retrieval`。
- 加 Bearer token 校验。
- 复用当前检索、tenant、permission 过滤。
- 增加单元测试和一条 Dify 示例请求。

### Phase 3: vibe-code OpenAPI 工具适配

- 生成或补齐 Dify 可导入的 OpenAPI schema。
- 给 `create_codeagent_task` 补 `console_url` 包装输出。
- 让 Dify 只调用任务 API，不直接操作 Redis 或数据库。

### Phase 4: Dify 应用配置

- 创建 `工程助手 Chatflow`。
- 创建 `CodeAgent 长任务 Workflow`。
- 注册 RAG External Knowledge。
- 导入 vibe-code Custom Tool。
- 配置服务端密钥，不把 token 放到前端。

### Phase 5: 验收

- 通用问题不会触发项目检索。
- 知识问答能通过 RAG 返回引用来源。
- 工程任务能在 vibe-code 创建 task，并在控制台看到事件流。
- 无权限用户不能创建受限 agent/task。
- RAG 和 vibe-code 的 `tenant_id`、`permission_tags` 不被 Dify 绕过。

## 第一版验收用例

1. 用户问：`404 是什么意思`
   - 期望：Dify 直接回答通用概念，不创建 CodeAgent task。
2. 用户问：`这个项目的 RAG 是怎么接入 CodeAgent 的`
   - 期望：Dify 走 RAG External Knowledge，回答包含来源。
3. 用户说：`帮我分析 /api/v1/code-agent/tasks 返回 422 的原因`
   - 期望：Dify 创建 CodeAgent task，返回 `task_id` 和控制台链接。
4. 用户问：`刚才那个任务跑到哪了`
   - 期望：Dify 调 task status/events，输出状态和过程摘要。
5. 使用低权限用户创建 DBA/SQL 相关任务
   - 期望：vibe-code RBAC 拦截，Dify 输出权限不足。

## 不迁移到 Dify 的部分

- Redis Streams、retry schedule、DLQ。
- worker 执行器。
- PostgreSQL task/session/event/audit 表。
- readonly SQL 权限确认。
- RAG 向量库、知识构建、answer override、feedback promotion。
- `/console` 实时进度页。

这些能力保留在后端，Dify 只通过受控 API 调用。
