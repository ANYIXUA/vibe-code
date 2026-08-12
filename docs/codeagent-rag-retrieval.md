# CodeAgent RAG 检索

检索层按 scope 分工并保持引用可追踪：知识 scope 通过独立的 `D:\AgentAIProgect\RAG` 服务完成，代码 scope 由 `vibe-code` 本地代码索引完成。知识链路的真实路径是 `RAG POST /query -> embedding -> PostgreSQL/pgvector + BM25 -> cross-encoder rerank`；`vibe-code` 只消费 HTTP sources 和 trace，不直接读写知识向量库。

## 数据来源

- 知识 scope：RAG `/query` 中的 PostgreSQL/pgvector 与 BM25 混合召回结果，经 cross-encoder 重排后返回。
- 代码 scope：`vibe-code` 本地代码索引。

- `app/`、`alembic/`、`ops/` 下的代码和配置。
- `README.md` 和 `docs/` 下的 Markdown 文档。
- 从代码中发现的 FastAPI 路由、函数、类和调用关系。
- 运维手册、监控配置、告警配置和交付文档。

## 检索策略

当前实现包含：

- 基于 token 的关键词匹配。
- 路径、标题、符号名和正文综合评分。
- 按分数排序并返回 Top-K。
- 返回 `path`、`line_start`、`line_end`、`citation`、`score` 和 `match_reason`。
- 根据意图选择代码检索、文档检索或混合上下文检索。

本地命中使用 `local_keyword`，不表示 `vibe-code` 本地执行了向量召回或重排。外部 RAG 节点启用时，API 的策略名会追加 `+external_rag`；是否真实使用 embedding、pgvector 和 cross-encoder，以 RAG 响应中的 `rag_trace` 为准。

## 外部 RAG HTTP 节点

外部 RAG 节点通过配置启用，默认关闭：

```dotenv
RAG_NODE_ENABLED=false
RAG_NODE_BASE_URL=http://rag-api:8000
RAG_NODE_TIMEOUT_SECONDS=30
RAG_NODE_TOP_K=5
RAG_NODE_TENANT_ID=default
RAG_NODE_PERMISSION_TAGS=public
RAG_NODE_FAIL_OPEN=true
```

超时覆盖完整的 `/query` 链路（embedding、混合召回、cross-encoder 重排和回答生成）；生产默认值为 30 秒，避免真实重排请求被较短的客户端超时误判为 RAG 不可用。

启用后，只有 `deepresearch_retrieval` MCP 工具内部的知识 scope 会调用 RAG 服务的 `POST /query`，请求中传递 `question`、`top_k`、`session_id`、`user_id`、`tenant_id` 和 `permission_tags`。RAG 返回的 sources 会被映射为 `source_type=external_rag` 的 retrieval hit，并保留稳定 citation，例如 `rag:<collection>:<chunk_id>`。`search_knowledge_base`、`knowledge_search`、`coding_standard_search`、`table_schema_search`、`api_doc_search` 和 `error_code_query` 都是 local-only 工具，不会解析或调用外部 RAG client。

外部 RAG 不拥有 `vibe-code` 的任务、审计、RBAC 或 WebSocket 边界。`vibe-code` 仍负责：

- 创建任务和写入事件。
- 根据当前用户和角色决定允许访问的上下文。
- 把外部 RAG hit 送入 DeepResearch reader 和 gap analyzer。
- 把 DeepResearch 的结构化 Observation 返回给动态 Agent，由模型基于当前证据决定继续调用本地代码、日志、Web 工具还是结束。

如果 RAG 节点不可用，默认 `RAG_NODE_FAIL_OPEN=true` 表示退回本地关键词检索。该路径不能静默伪装成正常知识检索：Observation 保留 outage status 和 `fallback_strategy=local_keyword`，用户回复带固定的 `[检索降级]` 前缀。设置 `RAG_NODE_FAIL_OPEN=false` 时不加入本地文档命中，Observation 使用 `fallback_strategy=fail_closed`，同时仍保留原始 outage status。生产环境打开外部 RAG 前，应先验证 RAG `/ready`、租户映射、权限标签和离线 RAG 质量门禁。

## 离线评测

仓库提供轻量 RAG 评测能力，用来让检索质量可对比、可回归：

```bash
python -m app.cli.evaluate_rag --top-k 5 --pretty
```

默认评测集位于 `tests/fixtures/rag_eval_cases.json`。每条 case 包含 query、intent、expected_paths、expected_citations 和 description。

当前指标包括：

- `hit_at_k`：Top-K 中是否至少命中一个期望路径。
- `recall_at_k`：命中的期望路径数量 / 期望路径总数。
- `mrr`：第一个期望路径命中的倒数排名。
- `citation_hit_rate`：期望 citation 前缀在返回 citation 中的命中比例。

当前评测已经升级为 CI 阈值门禁，默认阈值位于 `config/rag_quality_gate.json`。可以通过下面命令在流水线或发布前检查中执行：

```bash
python -m app.cli.evaluate_rag --top-k 5 --gate --thresholds config/rag_quality_gate.json
```

第一版阈值是 `vibe-code` 本地检索的 MVP 防退化门槛，不替代外部 RAG 的线上 trace 验收。RAG 的 embedding、PostgreSQL/pgvector + BM25 混合召回和 cross-encoder 重排应通过真实 `/query` 验证；同一批 case 可以继续用于对比质量变化并逐步提高阈值。

## 与 Agent 工作流的关系

当前唯一运行时是 `dynamic-agent-v1`。它不是固定 Planner/Executor 节点图，也不会预先创建固定步骤；`AgentRuntime` 每一轮把 MCP tool definitions 与已有 Observation 交给模型，模型选择调用一个工具或结束。所有工具调用先经过 `ToolPolicyGateway` 的权限、风险、确认、审计与结果投影，再由 MCP server 执行。

```text
Task API -> Redis Stream -> Worker -> AgentRuntime(dynamic-agent-v1)
                                      |
                                      v
                         model chooses tool or finish
                                      |
                                      v
AgentRuntime -> ToolPolicyGateway -> MCP server -> deepresearch_retrieval -> RAG POST /query
                                      |
                                      +-> local-only code/docs/log/SQL/sandbox tools
```

外部 RAG 只允许通过 `deepresearch_retrieval` 请求。模型调用它时应显式给出 `retrieval_scopes`；为了兼容旧 MCP 调用，server 会在 scope 缺失或为空时根据 query 与 intent 确定性推断：普通知识问题使用 `docs`，代码、schema、standards 与 API 线索映射到对应的精确 scope。任何未知 scope 都会在进入检索图前被拒绝。

代码、符号、调用图、README、schema 和编码规范等 legacy MCP 工具继续提供本地证据。它们可被模型独立选择，但不能成为外部 RAG 的旁路。只读 SQL、日志和 sandbox 工具仍保持各自的 Gateway 策略边界。

## DeepResearch 检索子图

DeepResearch 是一个 MCP 工具内部的检索子图，不是主运行时的固定阶段。它对外返回一次 Tool Observation，不改变任务 API、任务表、Worker、WebSocket 或控制台边界。

子图运行顺序为：

```text
initial_search -> reader -> gap_analyzer -> replanner/next_search -> conflict_verification_search -> complete
```

- `initial_search` 根据用户问题、意图和 `retrieval_scopes` 执行首轮广度检索。
- `reader` 从命中资料中抽取 `research_evidence`，每条证据包含 claim、citation、source_type、confidence、supports_query 和 conflict_key。
- `gap_analyzer` 计算证据质量，检查有效证据数、citation 覆盖数、平均置信度、缺口分析和冲突验证需求。
- `replanner` 在证据不足时生成下一轮更聚焦的检索问题，`next_search` 继续检索并合并去重。
- `conflict_verification_search` 在发现资料结论不一致时补充支持或反驳证据。
- `complete` 返回 `retrieved_context`、`research_evidence`、`research_rounds`、`evidence_score`、`gaps`、`conflicts`、`retrieval_quality`，以及同一严重度 bundle 中的 `rag_status`、trace、fallback strategy。

DeepResearch 自己负责证据去重、缺口分析、冲突复核和有限轮次的补充检索。它不会规定主 Agent 下一步必须调用 Web、源码或日志工具；下一步仍由模型根据 Observation 动态选择，并由 Verifier 在结束前检查证据与声明是否匹配。

WebSocket 展示动态运行时实际产生的工具调用、策略判定、Observation、验证与终态事件；不存在由检索分数强制触发的一组固定阶段事件。

## 防护规则

- 回答应引用检索到的上下文或代码位置。
- 检索没有命中时不能伪造引用。
- 敏感工具不会因为检索命中而自动执行。
- 检索命中数量会进入 Prometheus 指标。
- 可通过 `POST /api/v1/code-agent/retrieval/cache/clear` 清理检索缓存和代码索引缓存。

## 后续增强

- 为外部 RAG trace 增加持续质量和延迟看板。
- 扩充 embedding、混合召回和 cross-encoder 重排的离线对比集。
- 增量索引代码和文档变化。
- 补充 NDCG、分意图统计和人工标注集。
