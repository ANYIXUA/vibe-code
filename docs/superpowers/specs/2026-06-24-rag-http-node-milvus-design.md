# RAG HTTP 节点与 Milvus 本地共享设计

## 背景

`vibe-code` 当前已经有真实的 CodeAgent 主链路：任务持久化、Redis 队列、Worker、SSE 回放、RBAC、工具治理和 DeepResearch 证据质量门控都在本仓库内闭环。检索入口集中在 `app.services.codeagent_retrieval.retrieve_context_for_scopes()`，DeepResearch 只消费这个入口返回的上下文。

`D:\AgentAIProgect\RAG` 当前是独立 RAG 服务，提供 `POST /query` 和 `POST /query/stream`，请求模型包含 `tenant_id`、`permission_tags`、`session_id` 和 `top_k`。它内部已经有 `VectorStore` Protocol 和 `create_vector_store(settings)` 工厂，当前实现是 PostgreSQL/pgvector，并且 Redis 已用于会话记忆、人工快答和热答缓存。

本设计选择把 RAG 项目作为 `vibe-code` Agent 的 HTTP 检索节点接入，同时在本地开发阶段复用 Redis 和 Milvus。重点是复用基础设施和检索能力，不把两个仓库合并成一个运行时。

## 目标

1. `vibe-code` 的 Agent retrieval 阶段可以通过 HTTP 调用外部 RAG 服务，并把结果转成现有 `retrieved_context`、`research_evidence` 和 `retrieval_quality` 可消费的数据。
2. 本地开发可以用同一套 Redis 和 Milvus 容器支持 `vibe-code` 与 `RAG`，但 key、collection 和职责边界必须隔离。
3. Milvus 迁移发生在 `RAG` 仓库内部，通过新增 `MilvusVectorStore` provider 替换 pgvector 检索实现，保留 pgvector 回退。
4. `vibe-code` 继续作为审计、权限、任务状态和 SSE 的主边界，外部 RAG 不能绕过 RBAC 和 DeepResearch 证据门控。

## 非目标

1. 不把 `D:\AgentAIProgect\RAG` 的源码整体迁入 `vibe-code`。
2. 不让 `vibe-code` 直接读写 Milvus collection。
3. 不在第一阶段改动 CodeAgent 任务表、SSE 路径、Worker 队列协议或控制台入口。
4. 不把 Redis 作为跨系统共享业务状态；只共享服务实例，业务 key 必须分前缀和用途。

## 推荐方案

采用 HTTP 服务节点方案：

```text
vibe-code LangGraph
  planner
    -> retrieval
       -> local retrieval fallback
       -> RAGKnowledgeClient
          -> RAG /query
             -> Redis memory/cache
             -> Milvus vector store
       -> DeepResearch reader/gap_analyzer
    -> code_analyst
    -> tool_executor
    -> reviewer
    -> writer
```

`vibe-code` 新增 `RAGKnowledgeClient`，通过配置控制是否启用外部 RAG：

- `RAG_NODE_ENABLED`
- `RAG_NODE_BASE_URL`
- `RAG_NODE_TIMEOUT_SECONDS`
- `RAG_NODE_TOP_K`
- `RAG_NODE_TENANT_ID`
- `RAG_NODE_PERMISSION_TAGS`
- `RAG_NODE_FAIL_OPEN`

默认建议：开发环境可以启用，生产默认关闭；`fail_open=true` 时 RAG 请求失败回退到本地检索，`fail_open=false` 时把失败写入检索质量缺口。

## 数据流

`vibe-code` 发起请求时，从当前用户、角色或配置映射出 RAG user context：

```json
{
  "question": "用户问题或 DeepResearch 改写后的查询",
  "top_k": 5,
  "session_id": "codeagent task/session id",
  "user_id": "authenticated username",
  "tenant_id": "default or mapped tenant",
  "permission_tags": ["public", "role:developer"]
}
```

RAG 响应中的 sources、trace 和 answer metadata 需要转成 `vibe-code` 检索 hit：

- `source_type`: `external_rag`
- `path`: RAG source path、document id 或 source name
- `title`: RAG source title
- `content`: chunk text 或 source excerpt
- `score`: retrieval score
- `line_start` / `line_end`: 无法确定时使用 `1`
- `citation`: 稳定引用，例如 `rag:<collection>:<chunk_id>`
- `retrieval_strategy`: `external_rag+milvus` 或 RAG 返回的 provider
- `match_reason`: 包含 `tenant_id`、权限过滤状态和 RAG trace 摘要

DeepResearch 后续 `reader`、`gap_analyzer`、`retrieval_gate` 不需要知道底层是本地关键词还是 RAG/Milvus，只看 citation、score 和 content。

## 本地共享基础设施

本地开发建议提供一个 overlay compose 或根级 dev compose，网络中包含：

- `redis`: 供 `vibe-code` 队列、RAG 会话记忆、RAG 快答缓存复用。
- `milvus`: 供 `RAG` 向量检索复用。
- `rag-api`: 连接 Redis 与 Milvus，暴露 `/query`、`/query/stream`、`/ready`。
- `codeagent-api` / `codeagent-worker`: 连接同一 Redis 实例，但使用独立 stream/key 配置。

Redis key 分区规则：

- `vibe-code` 保持现有 `codeagent_*` stream/key。
- `RAG` 使用 `rag:*` 或现有 RAG memory prefix。
- 禁止一个系统扫描、删除或解释另一个系统的 key。

Milvus collection 分区规则：

- collection 由 `RAG` 的 `collection_name` 和知识版本控制。
- `vibe-code` 只通过 `/query` 传 `tenant_id` 和 `permission_tags`。
- 多租户和权限过滤仍由 `RAG` 在检索前后执行，并由 `vibe-code` 在证据层继续复核。

## RAG 侧 Milvus provider

`RAG` 新增 `MilvusVectorStore`，实现现有 `VectorStore` Protocol：

- `count`
- `reload`
- `clear`
- `upsert`
- `delete_by_document_ids`
- `search`
- `search_by_error_code`

配置扩展：

- `RAG_VECTOR_STORE_PROVIDER=milvus`
- `RAG_MILVUS_URI`
- `RAG_MILVUS_TOKEN`
- `RAG_MILVUS_COLLECTION`
- `RAG_MILVUS_DIMENSION`
- `RAG_MILVUS_METRIC_TYPE=IP` 或 `COSINE`

Milvus schema 至少包含：

- primary key: `chunk_id`
- vector field: `embedding`
- scalar fields: `collection_name`, `document_id`, `chunk_text`, `metadata`, `tenant_id`, `permission_tags`, `error_code`, `status`, `priority`, `updated_at`

pgvector provider 继续保留，便于本地回退、对照评测和迁移校验。

## 错误处理

`RAGKnowledgeClient` 将错误分成三类：

1. `disabled`: 未启用外部 RAG，直接走本地检索。
2. `unavailable`: RAG 超时、连接失败、`/ready` 不通过。根据 `RAG_NODE_FAIL_OPEN` 回退或阻断。
3. `bad_response`: RAG 返回结构不符合预期。记录缺口并回退，避免污染 evidence。

所有错误都要进入 `retrieval_quality.gaps` 或 `match_reason`，不能静默吞掉。控制台 SSE 仍只暴露 `vibe-code` 任务事件，后续如果接 `/query/stream`，也应转换成内部 retrieval 子事件，而不是把外部 SSE 原样透传给前端。

## 测试策略

`vibe-code`：

- 单元测试 `RAGKnowledgeClient` 请求体、超时、错误分类和响应映射。
- 单元测试 `retrieve_context_for_scopes()` 在 RAG 启用、禁用、失败回退时的结果。
- 工作流测试保持 DeepResearch 证据门控：外部 RAG 命中必须产生 citation；外部 RAG 失败不能绕过 `retrieval_gate`。
- API/RBAC 测试确认清缓存、任务事件和普通检索接口不被外部 RAG 改坏。

`RAG`：

- `MilvusVectorStore` 使用 fake client 或测试容器覆盖 upsert、search、delete、count。
- 保留 pgvector 测试，并新增 provider factory 测试。
- 用同一批离线评测 case 对比 pgvector 与 Milvus 的 hit、recall、MRR 和 citation 命中。
- `/ready` 必须能报告当前 provider、collection、record count 和失败原因。

## 分阶段实施

第一阶段：接入 HTTP 节点。

- 在 `vibe-code` 增加 RAG 节点配置和 `RAGKnowledgeClient`。
- 将 RAG 结果映射为现有 retrieval hit。
- 保留本地检索回退。
- 更新文档、env example、进展页和测试。

第二阶段：共享本地 Redis 与 compose。

- 增加本地 overlay compose 或说明文档。
- 明确 Redis key prefix 和端口。
- 验证 `vibe-code` queue、RAG memory、RAG query 都能共存。

第三阶段：RAG 内部迁移 Milvus。

- 在 `RAG` 仓库实现 `MilvusVectorStore` provider。
- 更新 storage 配置、docker compose、env example 和 ready 检查。
- 用离线 refresh 写入 Milvus，跑在线查询与评测。

第四阶段：灰度打开。

- `vibe-code` 默认本地检索，按配置打开外部 RAG。
- 对比本地检索、RAG/pgvector、RAG/Milvus 的质量和延迟。
- 指标稳定后再把外部 RAG 作为默认 retrieval source。

## 验收标准

1. `vibe-code` 在 RAG 服务不可用时仍能完成现有本地检索测试。
2. `vibe-code` 在 RAG 服务可用时能把 RAG sources 转成带 citation 的 DeepResearch evidence。
3. `RAG` 可以通过配置在 pgvector 和 Milvus provider 之间切换。
4. 本地共享 Redis 不导致 key 冲突、队列误消费或缓存误删。
5. Milvus ready 检查能报告 collection 状态和记录数。
6. 离线 RAG 评测能对比迁移前后质量，失败时阻止声称迁移完成。
