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
RAG_NODE_TIMEOUT_SECONDS=5
RAG_NODE_TOP_K=5
RAG_NODE_TENANT_ID=default
RAG_NODE_PERMISSION_TAGS=public
RAG_NODE_FAIL_OPEN=true
```

启用后，`retrieve_context_for_scopes()` 会调用 RAG 服务的 `POST /query`，请求中传递 `question`、`top_k`、`session_id`、`user_id`、`tenant_id` 和 `permission_tags`。RAG 返回的 sources 会被映射为 `source_type=external_rag` 的 retrieval hit，并保留稳定 citation，例如 `rag:<collection>:<chunk_id>`。

外部 RAG 不拥有 `vibe-code` 的任务、审计、RBAC 或 SSE 边界。`vibe-code` 仍负责：

- 创建任务和写入事件。
- 根据当前用户和角色决定允许访问的上下文。
- 把外部 RAG hit 送入 DeepResearch reader 和 gap analyzer。
- 在证据不足时通过 `context_evaluator` 发出 `evidence_insufficient` 事件，并进入三层降级管道：先尝试联网博查，再视情况进入源码/日志现场排查。

如果 RAG 节点不可用，默认 `RAG_NODE_FAIL_OPEN=true` 表示退回本地关键词检索。该路径不能静默伪装成正常知识检索：用户回复必须以固定的 `[检索降级]` 前缀开头；当前不可用提示是 `[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。`。生产环境打开外部 RAG 前，应先验证 RAG `/ready`、租户映射、权限标签和离线 RAG 质量门禁。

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

Planner 会先识别意图和工具需求，并创建 PlanStep。Executor 在证据收集步骤中通过 ReAct Action 调用 `deepresearch_retrieval` 和相关检索工具：

- 代码排查：优先检索代码、符号和 API 文档。
- 文档问答：优先检索 README、docs 和 API 参考。
- SQL/数据问题：保留只读 SQL 工具边界，同时检索表结构和相关文档。
- 代码评审：检索代码、调用图和编码规范。

代码索引由 Executor 在代码检查 PlanStep 中调用 `code_symbol_search`、`call_graph_query`、`grep_search_pattern` 或 `view_source_code` 得到 Observation。

## DeepResearch 检索子图

主 LangGraph 工作流现在是 `planner -> executor_react -> context_evaluator -> web_search/runtime_exploration -> planner`。DeepResearch 检索子图作为 Executor 的 `deepresearch_retrieval` Action 运行，对外不改变 API、任务表、Worker、SSE 路径和控制台入口。

子图运行顺序为：

```text
initial_search -> reader -> gap_analyzer -> replanner/next_search -> conflict_verification_search -> complete
```

- `initial_search` 根据用户问题、意图和 `retrieval_scopes` 执行首轮广度检索。
- `reader` 从命中资料中抽取 `research_evidence`，每条证据包含 claim、citation、source_type、confidence、supports_query 和 conflict_key。
- `gap_analyzer` 计算证据质量，检查有效证据数、citation 覆盖数、平均置信度、缺口分析和冲突验证需求。
- `replanner` 在证据不足时生成下一轮更聚焦的检索问题，`next_search` 继续检索并合并去重。
- `conflict_verification_search` 在发现资料结论不一致时补充支持或反驳证据。
- `complete` 返回 `retrieved_context`、`research_evidence`、`research_rounds`、`evidence_score`、`gaps`、`conflicts` 和 `retrieval_quality`。

默认质量阈值保守设置在代码中：单条资料置信度不低于 0.45 才能进入支持证据集合，最终至少需要 3 条有效证据、至少 2 个 citation、平均证据置信度不低于 0.55，最多 3 轮检索。Context Evaluator 会额外维护 `rerank_score`、`context_quality`、`is_hallucination_risk` 和 `search_source`：内网 RAG 最高重排分数不低于 0.75 时直接走 Agent 分析；低于 0.75 时先调用 `web_search_engine` 联网博查；外网也不足时再进入 `runtime_exploration`，通过 `grep_search_pattern`、`fetch_latest_logs` 等 MCP 工具获取现场证据。最终仍无证据时，系统返回标准拒绝响应并建议一键转人工或呼叫专家。

SSE 的 `context_retrieved` 事件保持不变，但 payload 会带上 `research_rounds`、`evidence_score`、`retrieval_quality`、`gaps`、`conflicts` 和 `evidence_count`。低质量场景还会出现 `context_evaluated`、`web_search_started`、`web_search_completed` 和 `runtime_exploration_started`，前端刷新或回放时仍能看到完整降级路径。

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
