# RAG Vector 与 Rerank 检索链路接入设计

## 背景

`vibe-code` 当前唯一生产执行路径是 `dynamic-agent-v1`。Agent 通过 `ToolPolicyGateway` 和 MCP 调用 `deepresearch_retrieval`，再由 `app/services/codeagent_retrieval.py` 执行检索。现有本地检索实际采用关键词、标题、路径和领域提示打分；命中项中的 `bm25+local_vector+rerank` 只是策略标签，并没有调用真实向量库或在线重排。

仓库已经具备 `RAGKnowledgeClient`，可以选择性调用 `D:\AgentAIProgect\RAG` 的 `POST /query`。RAG 服务已经实现 query embedding、PostgreSQL/pgvector 与 BM25 混合召回，并保留 rerank 接口和 trace，但当前 `rerank_provider=none`。当前运行环境中 `rag-postgres` 和 `rag-redis` 已停止，导致 `rag-api` 无法解析 `postgres`，`/health` 与 `/ready` 返回 500。

本设计将知识检索接入 RAG 的 pgvector 和本地 cross-encoder，同时保留本地代码索引，并确保 RAG 不可用时可以继续回答且向用户明确披露降级。

## 目标

- `docs`、`standards`、`schema` 知识域通过 RAG `/query` 使用真实 embedding、pgvector、BM25 和 cross-encoder rerank。
- `code`、`code_symbols`、`call_graph`、`api_docs` 继续使用 `vibe-code` 本地代码与项目文档索引。
- 所有工具执行继续经过 `ToolPolicyGateway -> MCP Client -> MCP Server`，Agent Runtime 不直接访问 RAG 或向量库。
- RAG 不可用时 fail-open 到本地关键词检索，同一轮 DeepResearch 不重复等待已经失败的 RAG 节点。
- RAG 不可用或内部向量化/重排降级时，状态进入 MCP Observation、任务结果和用户回复。
- 用户回复中的降级标注由 Runtime 确定性添加，并由 Verifier 再次校验，不能只依赖模型遵守提示词。
- 用自动化测试和真实请求证明 pgvector 与 rerank 实际执行，而不是只检查配置值或策略名。

## 非目标

- 不在 `vibe-code` 内新建或复制向量库。
- 不把 `vibe-code` 源码同步到 RAG；代码、符号和调用图仍由本地索引处理。
- 不新增由模型自由选择的第二个 `rag_query` MCP 工具。
- 不让 `vibe-code` 直接调用 Model Gateway 的 embedding 或 rerank 接口。
- 不改变现有任务 API、Worker、SSE 主路径或 `dynamic-agent-v1` 运行时版本。

## 方案选择

采用“增强现有 DeepResearch 检索契约”方案：`deepresearch_retrieval` 保持为唯一 MCP 入口，内部按 scope 将知识检索路由到外部 RAG，将代码检索路由到本地索引，然后合并证据并向后传递 RAG 状态。

未采用以下方案：

- 独立 `rag_query` MCP 工具：模型可能跳过 RAG，且需要额外编排与结果合并。
- Agent Runtime 直连 RAG：会绕过当前 MCP 与策略网关边界。
- `vibe-code` 自建向量索引：会与 RAG 重复管理 embedding、索引、权限和数据生命周期。

## 架构与职责边界

```text
Agent Runtime
  -> ToolPolicyGateway
  -> MCP deepresearch_retrieval
      -> docs / standards / schema
           -> RAG POST /query
           -> query embedding
           -> pgvector + BM25 hybrid retrieval
           -> cross-encoder rerank
           -> sources + trace
      -> code / code_symbols / call_graph / api_docs
           -> vibe-code local index
      -> merge + dedupe + evidence quality evaluation
  -> Verifier
  -> final user response
```

### RAG 仓库职责

- 管理 embedding 模型、PostgreSQL/pgvector、BM25、cross-encoder、知识库权限过滤和检索 trace。
- 生产镜像安装 `rerank` 可选依赖，并为 Hugging Face 模型缓存提供持久卷。
- 使用 `retrieval_mode=hybrid`、`rerank_provider=cross-encoder`、`rerank_trigger=always` 和 `rerank_candidate_k=20`。
- 保持 rerank 失败时回退粗排结果的现有行为，并在 trace 中写入 `rerank_failed`。
- `/ready` 继续证明活动 collection 和 pgvector 记录可用；真实 `/query` 负责证明 embedding 与 rerank 的运行状态。

### vibe-code 仓库职责

- `RAGKnowledgeClient` 只通过 RAG HTTP API 获取知识命中，不读写 RAG 数据库。
- API 和 Worker 都透传相同的 `RAG_NODE_*` 配置。
- 本地 Docker Desktop 使用 `RAG_NODE_BASE_URL=http://host.docker.internal:18080`；其他环境通过同一变量提供内部服务地址。
- DeepResearch 在一次执行内聚合 RAG 状态和 trace，并把最严重状态保留到最终结果。
- 对混合 scope 保证外部知识证据与本地代码证据各自保留，不用不可比较的原始分数做全局排序。

## Scope 路由与结果合并

Scope 分为两组：

- RAG 知识域：`docs`、`standards`、`schema`。
- 本地域：`code`、`code_symbols`、`call_graph`、`api_docs`。

路由规则：

1. 只有 RAG 知识域时，优先返回 RAG rerank 后的结果；RAG 不可用时使用本地文档关键词检索。
2. 只有本地域时不调用 RAG，`rag_status=not_applicable`。
3. 混合 scope 时分别检索两组数据并先在组内按 citation 去重。RAG 组取得 `ceil(top_k / 2)` 个名额，本地组取得 `floor(top_k / 2)` 个名额；任一组命中不足时，由另一组按原有排序补齐剩余名额。
4. RAG 首次返回 `unavailable` 或 `bad_response` 后，本轮 DeepResearch 后续搜索不再调用 RAG，以免累计多个网络超时。
5. RAG 返回成功但没有命中时保持 `rag_status=ok`，由证据质量门禁决定是否继续补检索，不把“零命中”等同于服务不可用。

## 数据契约

内部检索结果从裸 `list[hits]` 扩展为批次结果。兼容旧调用方的 `retrieve_context_for_scopes()` 仍可只返回 hits；DeepResearch 使用包含状态的新入口。

```json
{
  "hits": [],
  "rag_status": "ok | degraded | unavailable | disabled | bad_response | not_applicable",
  "rag_degradation_reason": null,
  "rag_trace": {
    "request_id": "request-id",
    "retrieval_mode": "hybrid",
    "vector_store_provider": "postgresql",
    "query_embedding_dimensions": 1024,
    "rerank_provider": "cross-encoder",
    "rerank_model": "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1",
    "rerank_applied": true,
    "rerank_skip_reason": null,
    "embedding_latency_ms": 0.0,
    "vector_search_latency_ms": 0.0,
    "rerank_latency_ms": 0.0
  },
  "fallback_strategy": null
}
```

状态定义：

- `ok`：RAG HTTP 请求和响应解析成功，向量检索正常；候选充分时 rerank 执行成功。
- `degraded`：RAG 可访问，但 trace 表明 embedding 失败、rerank 失败，或检索模式退化为 BM25。
- `unavailable`：连接失败、超时或 HTTP 错误。
- `disabled`：知识 scope 需要 RAG，但配置没有启用。
- `bad_response`：HTTP 成功但响应格式无法映射。
- `not_applicable`：本次 scope 不需要 RAG。

`bad_response`、`disabled` 与 `unavailable` 都触发本地 fail-open 和用户披露；`degraded` 保留 RAG 返回结果，但披露内部降级。

RAG trace 只保留诊断所需的白名单字段，不把完整原始响应、提示词、密钥或内部敏感数据写入 SSE 和最终任务结果。

## DeepResearch 状态传播

`DeepResearchState` 增加 RAG 状态、降级原因、trace、是否已尝试和 fallback 策略。每个检索节点返回批次结果：

- `initial_search` 首次决定是否访问 RAG。
- `next_search` 和 `conflict_verification_search` 在 RAG 已不可用时只执行本地检索。
- 多轮状态按严重度 `unavailable/bad_response/disabled > degraded > ok > not_applicable` 聚合。
- `complete` 把聚合结果写入 `retrieval_quality` 顶层字段和 MCP 返回值。

MCP Observation 必须包含可读摘要，例如 `RAG unavailable; local keyword fallback used`，同时保留结构化字段供 Runtime 和 Verifier 使用。

## Fail-open 与用户披露

当 RAG 不可用、未启用或响应无效时：

1. 保留本地关键词检索结果。
2. 设置 `fallback_strategy=local_keyword`。
3. Runtime 在最终回答前确定性添加固定前缀：

```text
[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。
```

当 RAG 可用但 embedding 或 rerank 内部失败时，使用：

```text
[检索降级] RAG 服务可用，但向量检索或重排未完整执行，本次结果使用了降级召回。
```

前缀最多添加一次。没有知识 scope、RAG 正常或只是零命中时不添加前缀。

`AgentContext` 从原始 Observation 提取检索降级状态。Verifier 增加确定性规则：存在 RAG 降级状态而最终回答缺少对应前缀时，返回 `RAG_DEGRADATION_NOT_DISCLOSED`。Runtime 的前缀注入和 Verifier 检查形成双重保护；即使模型忽略 Observation，也不会向用户静默隐藏降级。

## 配置与部署

### RAG

- 生产镜像安装 `.[commercial,rerank]`。
- Compose 为模型缓存提供持久卷。
- `RAG_RERANK_PROVIDER=cross-encoder`。
- `RAG_RERANK_MODEL=cross-encoder/mmarco-mMiniLMv2-L12-H384-v1`。
- `RAG_RERANK_TRIGGER=always`。
- `RAG_RERANK_CANDIDATE_K=20`。
- 启动 `postgres`、`redis`、`rag-api`；活动 collection 为空时执行离线刷新。

### vibe-code

- Compose 的 API 和 Worker 都透传 `RAG_NODE_ENABLED`、`RAG_NODE_BASE_URL`、`RAG_NODE_TIMEOUT_SECONDS`、`RAG_NODE_TOP_K`、`RAG_NODE_TENANT_ID`、`RAG_NODE_PERMISSION_TAGS` 和 `RAG_NODE_FAIL_OPEN`。
- 当前本地环境使用 `RAG_NODE_ENABLED=true`、`RAG_NODE_BASE_URL=http://host.docker.internal:18080` 和 `RAG_NODE_FAIL_OPEN=true`。
- 示例环境文件继续说明 RAG 拥有向量库，`vibe-code` 不直接配置 pgvector 连接。

## 错误处理

- 网络超时、连接失败和 HTTP 错误统一映射为 `unavailable`，保留经过截断和清洗的原因。
- RAG sources 或 trace 类型错误映射为 `bad_response`，不让异常结构进入证据集合。
- embedding 失败由 RAG 降级到 BM25，`vibe-code` 将其映射为 `degraded`。
- rerank 失败由 RAG 使用粗排结果，`vibe-code` 将其映射为 `degraded`。
- rerank 因候选数不超过 `top_k` 而跳过时不视为故障，但 trace 保留 `not_enough_candidates`。
- RAG 零命中不视为故障，继续由 DeepResearch 的证据数量、citation 和置信度门禁处理。
- 任何降级原因都不得包含 API Key、Authorization Header 或未经清洗的完整响应正文。

## 测试设计

### RAG 自动化测试

- 生产安装集合包含 rerank 依赖。
- `rerank_provider=cross-encoder` 能创建 reranker；单元测试通过替身避免下载真实模型。
- 候选数充足时 trace 包含 hybrid、PostgreSQL/pgvector、非空 embedding 维度和 `rerank_applied=true`。
- rerank 后每条结果同时保留 `retrieval_score` 与 `rerank_score`。
- rerank 异常时返回粗排结果，并记录 `rerank_failed` 与 degradation reason。

### vibe-code 自动化测试

- 知识 scope 调用 RAG，本地代码 scope 不调用 RAG。
- 混合 scope 同时保留外部知识证据和本地代码证据。
- RAG 成功响应映射 vector/rerank trace 白名单字段。
- RAG 超时后同一 DeepResearch 执行只尝试一次，并使用本地文档检索。
- `disabled`、`bad_response`、`unavailable` 和 `degraded` 状态进入 MCP Observation 与任务结果。
- Runtime 为两类降级添加正确且不重复的固定前缀。
- Verifier 拒绝没有披露 RAG 降级的回答，并接受带正确前缀的回答。
- 现有外部 RAG、DeepResearch、MCP、Runtime、Verifier 和 RAG 质量门禁测试保持通过。

## 真实链路验收

1. 启动 RAG 的 PostgreSQL、Redis 和 API，确认 `/health`、`/ready` 成功且活动向量 collection 非空。
2. 执行一次真实 `/query`，使用足够候选的知识问题，并确认 trace 同时满足：
   - `retrieval_mode=hybrid`
   - `vector_store_provider=postgresql`
   - `query_embedding_dimensions=1024`
   - `rerank_provider=cross-encoder`
   - `rerank_applied=true`
   - `rerank_score` 出现在返回来源中
3. 重启 `codeagent-api` 与 `codeagent-worker`，确认两者获得相同 RAG 配置。
4. 提交一个真实知识检索任务，确认 MCP 证据包含 `source_type=external_rag` 和 RAG trace。
5. 通过自动化故障注入让 RAG 调用失败，确认任务仍完成，使用本地命中，并在最终回答前显示固定降级前缀。
6. 恢复正常连接后再次提交请求，确认 pgvector 与 rerank 恢复执行且最终回答不再显示降级前缀。
7. 执行两个仓库的完整测试、编译检查、`vibe-code` RAG 质量门禁和相关容器健康检查。

## 完成标准

- 真实请求 trace 证明 pgvector 与 cross-encoder rerank 均参与知识检索。
- 代码类检索仍只经过本地索引，没有向 RAG 写入或同步源码。
- RAG 故障不阻断任务，但任何故障或内部降级都不会对用户静默。
- API、Worker、MCP、DeepResearch、Runtime、Verifier 和 SSE 使用一致的检索状态。
- 两个仓库的相关测试与完整回归通过，RAG 容器恢复健康。
