# Dify 主链路任务流迁移方案

日期：2026-07-02
分支：`dify-taskflow-plan`
方向更新：离线解析产物同步到 Dify 文档库，在线召回继续走现有 RAG/vibe-code 链路。

## 目标

把 `vibe-code` 和 `D:\AgentAIProgect\RAG` 的主要用户链路整理成 Dify 可编排的任务流，但不让 Dify 接管生产在线召回。

新的边界是：

- RAG 离线解析模块负责文档扫描、治理过滤、解析、清洗、`ParsedBlock`、质量门禁、结构化切片和增量 manifest。
- 离线解析后的文档或切片同步到 Dify 文档库，方便在 Dify 中管理、查看、标注和作为可视化知识资产。
- 在线问答、召回、权限过滤、Redis 记忆、answer override、feedback promotion 仍走现有 RAG 服务。
- CodeAgent 长任务、RBAC、Redis Streams、worker、SSE 进度、审计仍走 `vibe-code`。

本方案只保存迁移设计，不修改现有业务代码。

## 总体架构

```text
离线知识构建
  RAG data/ 或上传入口
    -> governance filter
    -> parser / OCR / table parser / MinerU fallback
    -> ParsedBlock
    -> parse quality gate
    -> structured chunks
    -> pgvector/full-text index
    -> manifest/refresh report
    -> Dify dataset documents/chunks sync

在线问答
  Dify Chatflow / Workflow
    -> intent route
    -> general answer: Dify LLM 或 vibe-code direct answer
    -> knowledge QA: call RAG /query or /query/stream
    -> engineering task: call vibe-code /api/v1/code-agent/tasks
    -> task status: call vibe-code task/events APIs
```

Dify 文档库是离线知识资产的承接面，不是生产在线召回的唯一来源。生产回答仍以 RAG 当前检索链路和 CodeAgent DeepResearch 链路为准。

## 当前系统边界

`vibe-code` 负责工程任务控制面：

- 用户登录和 RBAC。
- `POST /api/v1/code-agent/tasks` 创建 CodeAgent 异步任务。
- PostgreSQL 保存 session、message、task、task event、tool audit。
- Redis Streams 只保存轻量 `task_id`，worker 从数据库读取完整上下文。
- worker 执行 `planner -> retrieval -> code_analyst -> tool_executor -> reviewer -> writer`。
- `/api/v1/code-agent/tasks/{task_id}/events/stream` 给控制台推送进度。
- readonly SQL、日志查询、ticket 查询等工具仍由后端做权限和审计。

`RAG` 负责在线召回和知识问答：

- `/query` 和 `/query/stream` 提供在线问答。
- 在线链路包含会话改写、意图识别、查询改写、向量检索、BM25/hybrid、rerank、错误码精确匹配、答案生成和 trace。
- Redis conversation memory、answer override、feedback hot cache、promotion flow 属于 RAG 内部能力。
- `tenant_id` 和 `permission_tags` 在检索前过滤，不能只依赖 Dify 前端参数。

`RAG` 离线解析模块负责知识入库准备：

- `OfflineKnowledgeBuilder.refresh()` 扫描源目录，执行治理过滤和质量门禁。
- 解析模块把 Markdown、HTML、DOCX、XLSX、PDF、PPTX、字幕等资料转成统一 `Document` 和 `ParsedBlock`。
- PDF 解析可按配置走本地 PyMuPDF、OCR、DeepDoc、MinerU 或规则/轻量 ML 路线，并记录质量状态。
- 切片器基于 block 生成 chunk，把 `source_block_ids`、`section_path`、`page_number`、`tenant_id`、`permission_tags` 等轻量 metadata 写入索引。
- manifest 用 `content_hash`、parser version、chunker version、embedding model 和 PDF parser config fingerprint 判断增量刷新。

Dify 负责上层入口和知识资产管理：

- 用户入口、任务流编排、分支判断、LLM 节点、Custom Tool/OpenAPI 工具调用。
- 文档库接收 RAG 离线解析后的文档或 chunk。
- 不直接接管 Redis Streams、worker、RBAC、审计日志、RAG Redis 记忆或生产向量库生命周期。

## Dify 文档库同步设计

### 同步定位

Dify 文档库只接收已经过 RAG 离线治理和解析的内容。不要把未审核原始文件直接交给 Dify 自动切分后用于生产回答。

推荐同步两层数据：

1. 文档层：每个通过质量门禁的源文件在 Dify dataset 中对应一个 document。
2. 切片层：RAG 生成的结构化 chunk 可同步为 Dify segment，保留 `source`、`section_path`、`page_number`、`tenant_id`、`permission_tags`、`content_hash`、`parser_version`、`chunker_version` 等 metadata。

第一版可以先同步文档层文本，后续再把 RAG chunk 作为 Dify chunks/segments 精准写入。这样风险更低，先打通 Dify 文档库资产可见性。

### 同步方式

Dify Knowledge Base Service API 可用于管理 knowledge bases、documents 和 chunks。第一版使用服务端同步脚本或后台任务，不从浏览器直接调用 Dify API。

关键接口：

- `POST /datasets/{dataset_id}/document/create-by-text`
  - 用 RAG 清洗后的文档文本创建 Dify document。
  - Dify 会异步处理文档，需要记录返回的 `batch` 或 document id。
- `POST /datasets/{dataset_id}/document/create-by-file`
  - 只在需要保留原始文件时使用。
  - 默认不作为主路径，因为主路径要复用 RAG 的解析结果，而不是把原始文件交给 Dify 再解析一次。
- `GET /datasets/{dataset_id}/documents`
  - 用于按名称或分页对账。
- `POST /datasets/{dataset_id}/metadata`
  - 预创建 `tenant_id`、`permission_tags`、`source_path`、`content_hash`、`parser_version`、`chunker_version` 等 metadata 字段。
- `POST /datasets/{dataset_id}/documents/{document_id}/segments`
  - 后续精确同步 RAG chunk 时使用。
- `GET /datasets/{dataset_id}/documents/{document_id}/segments`
  - 用于对账 Dify 侧 chunk 状态。

### 同步状态表

建议在 RAG 侧增加同步状态记录，不直接依赖 Dify 文档名称反查：

```text
rag_dify_sync_state
  source_path
  document_id
  content_hash
  parser_version
  chunker_version
  dify_dataset_id
  dify_document_id
  dify_batch_id
  sync_status
  last_synced_at
  last_error
```

同步判断：

- manifest 中新增文件：创建 Dify document。
- manifest 中内容 hash 或 parser/chunker 版本变化：更新或重建对应 Dify document/segments。
- manifest 中删除文件：禁用或删除 Dify document，第一版建议禁用，保留审计余地。
- 质量门禁未通过：不同步到 Dify 文档库。

### Dify 中的 metadata 边界

同步到 Dify 的 metadata 保持轻量，避免把 RAG 文档级诊断报告完整塞进 Dify：

- 保留：`source_path`、`filename`、`title`、`business_module`、`tenant_id`、`permission_tags`、`section_path`、`page_number`、`content_hash`、`parser_name`、`parser_version`、`chunker_version`、`parse_quality_status`。
- 不保留或只摘要：PDF page reports、OCR 详细结果、外部解析器原始响应、签名上传地址、下载 URL、内部失败堆栈。
- Dify 侧 metadata 用于管理和过滤，不作为最终权限判定。最终权限仍由 RAG/vibe-code 后端执行。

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
   - `knowledge_qa`：调用现有 RAG `/query` 或 `/query/stream` 工具。
   - `codeagent_task`：调用 vibe-code Custom Tool 创建任务。
   - `task_status`：调用 vibe-code Custom Tool 查询任务状态和事件。
4. `Tool: rag_query`
   - 调用 `POST /query`。
   - 输入：`question`、`top_k`、`session_id`、`user_id`、`tenant_id`、`permission_tags`。
   - 输出：`answer`、`sources`、`trace.request_id`、`trace.retrieval_mode`、`trace.degradation_reason`。
5. `Tool: create_codeagent_task`
   - 调用 `POST /api/v1/code-agent/tasks`。
   - 返回 `task_id`、初始状态、控制台链接。
6. `Tool: get_codeagent_task`
   - 调用 `GET /api/v1/code-agent/tasks/{task_id}`。
   - 返回最终报告或当前状态。
7. `Tool: list_codeagent_task_events`
   - 调用 `GET /api/v1/code-agent/tasks/{task_id}/events`。
   - 用于 Dify 内展示过程摘要。
8. `Template Output`
   - 知识问答输出正式答案和来源摘要。
   - 异步任务输出任务已创建、当前状态、`task_id`、控制台链接。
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

### 3. RAG 知识问答 Workflow

用途：当用户只需要知识问答，不需要创建 CodeAgent 任务时，直接调用现有 RAG。

任务流：

1. `Start`
   - 输入：`query`、`tenant_id`、`permission_tags`、`session_id`、`top_k`。
2. `Tool: rag_query`
   - 调用现有 `/query`。
   - 不使用 Dify Knowledge Retrieval 节点作为生产召回。
3. `Template Output`
   - 直接使用 RAG 返回的答案和 sources。
   - 若 `trace.degradation_reason` 或 sources 为空，输出证据不足或降级原因。

### 4. Dify 文档库同步 Workflow

用途：把 RAG 离线解析产物同步到 Dify 文档库，供 Dify 管理界面查看和维护。

任务流：

1. `Trigger`
   - 手动触发、定时触发，或由 RAG `offline-refresh` 完成后触发。
2. `Tool: rag_offline_refresh`
   - 可选。调用 RAG 管理接口执行离线刷新。
   - 若刷新已由外部 CI/运维完成，此节点跳过。
3. `Tool: list_changed_manifest_entries`
   - 读取 manifest/refresh report，得到新增、变化、删除、跳过文件。
4. `Iteration`
   - 对每个通过门禁的文档执行同步。
5. `Tool: upsert_dify_document`
   - 创建或更新 Dify document。
6. `Tool: sync_dify_segments`
   - 后续阶段同步 RAG chunk 到 Dify segments。
7. `Output`
   - 输出同步数量、跳过数量、失败文件、Dify batch/document id。

## 需要新增的适配层

### RAG: Dify 文档库同步适配

第一版新增一个同步器或管理 API，而不是新增在线 `/retrieval`：

```text
RAG offline refresh
  -> manifest changed entries
  -> build Dify document payload
  -> call Dify Knowledge Base API
  -> store rag_dify_sync_state
```

建议能力：

- `POST /ops/dify-sync/run`
  - 触发同步。
  - 输入：`dataset_id`、`mode=changed|force|dry_run`。
  - 输出：created/updated/disabled/skipped/failed 统计。
- `GET /ops/dify-sync/status`
  - 查询最近同步状态。
- `GET /ops/dify-sync/documents/{source_hash}`
  - 查询单个源文件同步状态。

同步 payload 示例：

```json
{
  "name": "fault_cases.md",
  "text": "# 故障案例\n\n清洗后的文档正文...",
  "doc_form": "text_model",
  "doc_language": "Chinese",
  "original_document_id": "rag-doc-id"
}
```

如果同步 RAG chunk 到 Dify segment：

```json
{
  "segments": [
    {
      "content": "结构化 chunk 文本",
      "keywords": ["接口超时", "E203", "下游状态"]
    }
  ]
}
```

实现要求：

- Dify API Key 只存在服务端配置，不进入前端或 Dify 用户输入。
- 同步失败不能影响 RAG 在线召回。
- 同步状态必须可重试，避免重复创建同一文档。
- 低质量解析、待审核资料、权限不明确资料不进入 Dify 文档库。
- Dify 文档库中的 metadata 只能辅助管理，不能替代 RAG 的权限过滤。

### RAG: 在线问答工具适配

Dify 在线知识问答节点调用现有 RAG：

```http
POST /query
Content-Type: application/json
```

请求：

```json
{
  "question": "用户问题",
  "top_k": 5,
  "session_id": "rag_session_id",
  "user_id": "user-1",
  "tenant_id": "default",
  "permission_tags": ["public"]
}
```

响应由 RAG 当前 `RAGAnswer` 输出决定，Dify 只做格式化，不重新召回。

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
| “这个项目里 404 为什么会发生” | `codeagent_task` 或 `rag_query` | vibe-code DeepResearch / RAG `/query` | 带证据的工程回答 |
| “查一下某个模块怎么接 RAG” | `rag_query` | 现有 RAG 在线召回 | 带来源的知识回答 |
| “帮我分析这个线上问题” | `codeagent_task` | Redis Stream + worker | task_id + 控制台链接 |
| “这个任务跑到哪了” | `task_status` | task/events API | 状态和事件摘要 |
| “把最近离线解析结果同步到 Dify” | `dify_document_sync` | RAG manifest + Dify Knowledge API | 同步报告 |

## 错误处理

- RAG `/query` 无 sources：Dify 输出“未召回到足够证据”，保留 RAG trace request id。
- RAG 鉴权失败：输出“知识服务鉴权失败，请联系管理员”。
- Dify 文档库同步失败：记录 `rag_dify_sync_state.last_error`，不影响在线问答。
- Dify document indexing 未完成：同步任务返回 batch/document id，并标记 `sync_status=indexing`。
- vibe-code 创建任务失败：Dify 输出任务未创建，附失败原因摘要，不暴露堆栈。
- vibe-code task 不存在：输出“任务不存在或当前用户无权限访问”。
- worker 失败：读取 task status 和 events，输出失败阶段、可见错误摘要和下一步处理建议。

## 分阶段落地

### Phase 1: 保存方案和任务流设计

- 新分支保存本方案。
- 不修改现有业务代码。
- 明确 Dify 文档库只承接离线解析产物，在线召回仍走现有 RAG/vibe-code。

### Phase 2: RAG -> Dify 文档库同步

- 在 RAG 项目设计同步状态表或状态文件。
- 增加 Dify Knowledge Base API 客户端。
- 支持 `create-by-text` 同步清洗后的文档文本。
- 建立 metadata 字段清单。
- 用 manifest 判断新增、变化、删除。
- 增加 dry-run 和重试。

### Phase 3: RAG 在线问答工具

- 将现有 `/query` 包装成 Dify Custom Tool。
- Dify Chatflow 的知识问答路径调用该工具。
- 保留 RAG 的 session_id、tenant_id、permission_tags、trace 和 sources。

### Phase 4: vibe-code OpenAPI 工具适配

- 生成或补齐 Dify 可导入的 OpenAPI schema。
- 给 `create_codeagent_task` 补 `console_url` 包装输出。
- 让 Dify 只调用任务 API，不直接操作 Redis 或数据库。

### Phase 5: Dify 应用配置

- 创建 `工程助手 Chatflow`。
- 创建 `CodeAgent 长任务 Workflow`。
- 创建 `RAG 知识问答 Workflow`。
- 创建 `Dify 文档库同步 Workflow`。
- 导入 RAG `/query` 工具、RAG Dify sync 工具和 vibe-code task 工具。
- 配置服务端密钥，不把 token 放到前端。

### Phase 6: 验收

- 通用问题不会触发项目检索。
- 知识问答能通过现有 RAG `/query` 返回答案、sources 和 trace。
- 工程任务能在 vibe-code 创建 task，并在控制台看到事件流。
- Dify 文档库能看到 RAG 离线解析后的文档资产。
- Dify 文档库同步失败不会影响 RAG 在线问答。
- 无权限用户不能通过 Dify 绕过 `tenant_id`、`permission_tags` 或 vibe-code RBAC。

## 第一版验收用例

1. 用户问：`404 是什么意思`
   - 期望：Dify 直接回答通用概念，不创建 CodeAgent task。
2. 用户问：`这个项目的 RAG 是怎么接入 CodeAgent 的`
   - 期望：Dify 调 RAG `/query`，回答包含来源和 trace request id。
3. 用户说：`帮我分析 /api/v1/code-agent/tasks 返回 422 的原因`
   - 期望：Dify 创建 CodeAgent task，返回 `task_id` 和控制台链接。
4. 用户问：`刚才那个任务跑到哪了`
   - 期望：Dify 调 task status/events，输出状态和过程摘要。
5. 使用低权限用户创建 DBA/SQL 相关任务
   - 期望：vibe-code RBAC 拦截，Dify 输出权限不足。
6. 执行一次 RAG 离线刷新后同步 Dify 文档库
   - 期望：通过质量门禁的文档出现在 Dify dataset，未通过门禁的资料不同步。
7. 修改一篇文档后再次同步
   - 期望：manifest 识别 hash 或版本变化，Dify 侧对应 document 更新或重建，不重复创建孤儿文档。

## 不迁移到 Dify 的部分

- Redis Streams、retry schedule、DLQ。
- worker 执行器。
- PostgreSQL task/session/event/audit 表。
- readonly SQL 权限确认。
- RAG 在线向量检索、BM25/hybrid、rerank、answer override、feedback promotion。
- RAG 生产向量库和权限过滤。
- `/console` 实时进度页。

这些能力保留在后端，Dify 只通过受控 API 调用。Dify 文档库用于承接离线解析后的知识资产，不替代现有在线召回链路。

## 官方 API 依据

- Dify Knowledge Base API 支持通过 Service API 管理 knowledge bases、documents 和 chunks。
- `create-by-text` 和 `create-by-file` 都是异步处理，需要跟踪返回的 batch 或 indexing 状态。
- Dify documents 可以分页列出，对账同步状态。
- Dify chunks/segments API 可以后续用于写入 RAG 已生成的结构化 chunk。
- Dify metadata API 可创建自定义 metadata 字段，用于管理文档属性。
