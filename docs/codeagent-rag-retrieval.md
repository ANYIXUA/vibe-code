# CodeAgent RAG 检索

检索层采用“本地优先、引用可追踪”的策略。当前仓库重点实现可解释检索、代码/文档引用和离线评测 baseline，真实向量库、embedding 服务和在线 rerank 服务属于后续可替换增强。

## 数据来源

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

文档中的 `retrieval_strategy` 使用 `bm25+local_vector+rerank` 表示目标架构方向。当前仓库没有接入真实 embedding、向量库或在线 rerank 服务，面试时需要明确这个边界。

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

第一版阈值是 MVP 防退化门槛，不代表真实向量检索质量已经达到最终生产水平。后续接入 embedding、向量库、BM25 混合召回或 rerank 后，可以用同一批 case 对比检索质量变化，并逐步提高阈值。

## 与 Agent 工作流的关系

planner 会先识别意图和工具需求。retrieval 节点根据工具需求拉取上下文：

- 代码排查：优先检索代码、符号和 API 文档。
- 文档问答：优先检索 README、docs 和 API 参考。
- SQL/数据问题：保留只读 SQL 工具边界，同时检索表结构和相关文档。
- 代码评审：检索代码、调用图和编码规范。

code_analyst 节点会补充 AST 代码索引结果，让最终报告不仅有文档引用，也能引用具体代码符号和路由。

## DeepResearch 检索子图

主 LangGraph 工作流仍保持 `planner -> retrieval -> code_analyst -> tool_executor -> reviewer -> writer`。DeepResearch 改造只发生在 `retrieval` 节点内部，对外不改变 API、任务表、Worker、SSE 路径和控制台入口。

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

默认质量阈值保守设置在代码中：单条资料置信度不低于 0.45 才能进入支持证据集合，最终至少需要 3 条有效证据、至少 2 个 citation、平均证据置信度不低于 0.55，最多 3 轮检索。达到上限仍不足时，`retrieval_quality.status` 会标记为 `insufficient`，reviewer 和 writer 必须披露证据缺口、冲突状态和较低置信度。

SSE 的 `context_retrieved` 事件保持不变，但 payload 会带上 `research_rounds`、`evidence_score`、`retrieval_quality`、`gaps`、`conflicts` 和 `evidence_count`，前端刷新或回放时仍能看到完整检索质量状态。

## 防护规则

- 回答应引用检索到的上下文或代码位置。
- 检索没有命中时不能伪造引用。
- 敏感工具不会因为检索命中而自动执行。
- 检索命中数量会进入 Prometheus 指标。
- 可通过 `POST /api/v1/code-agent/retrieval/cache/clear` 清理检索缓存和代码索引缓存。

## 后续增强

- 接入 embedding 模型和向量库。
- 增加 BM25 + 向量混合召回。
- 增加 rerank。
- 增量索引代码和文档变化。
- 补充 NDCG、分意图统计和人工标注集。
