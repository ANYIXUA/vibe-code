# CodeAgent RAG 质量门禁

这份文档用于把 RAG 从“能跑 baseline”推进到“可进入 CI 阈值门禁”。它服务两个目标：一是面试时能讲清楚检索质量怎么证明；二是商业试点时能防止检索策略改动导致证据命中明显退化。

## 门禁目标

当前仓库的检索仍然是本地关键词、路径、标题、符号和正文综合评分，还没有接入真实向量库、embedding 服务和在线 rerank。因此第一版门禁不是追求高分，而是作为 MVP 试点的防退化门槛。

门禁关注四个指标：

- `hit_at_k`：Top-K 是否至少命中一个期望路径。
- `recall_at_k`：命中的期望路径数量 / 期望路径总数。
- `mrr`：第一个期望路径命中的倒数排名。
- `citation_hit_rate`：期望 citation 前缀在返回 citation 中的命中比例。

## 阈值配置

默认阈值配置在 `config/rag_quality_gate.json`：

```json
{
  "top_k": 5,
  "min_case_count": 5,
  "minimum_averages": {
    "hit_at_k": 0.4,
    "recall_at_k": 0.1,
    "mrr": 0.05,
    "citation_hit_rate": 0.2
  }
}
```

这些数值是当前 MVP 的最低防线。后续接入 BM25 混合召回、向量库、rerank 或人工标注集后，应逐步提高阈值，而不是长期停留在第一版。

## 运行方式

只看评测报告：

```bash
python -m app.cli.evaluate_rag --top-k 5 --pretty
```

执行质量门禁：

```bash
python -m app.cli.evaluate_rag --top-k 5 --gate --thresholds config/rag_quality_gate.json
```

如果任一指标低于阈值，CLI 会在输出 JSON 后以退出码 `1` 结束。这样 CI/CD 可以直接把它作为发布门禁。

## CI/CD 接入

`.github/workflows/ci.yml` 已经在后端门禁中执行：

```bash
python -m app.cli.evaluate_rag --top-k 5 --gate --thresholds config/rag_quality_gate.json
```

这条命令会和 `python -m pytest -q`、`alembic upgrade head`、`npm run build`、`docker build` 一起组成试点发布前的基础质量门禁。

## 失败处理

如果门禁失败，先不要直接调低阈值。推荐按下面顺序排查：

1. 查看 JSON 输出里的 `quality_gate.failed_metrics`，确认失败的是 hit、recall、MRR 还是 citation。
2. 查看失败 case 的 `returned_paths` 和 `returned_citations`，判断是检索召回问题还是 citation 生成问题。
3. 如果是新增文档影响排序，调整检索 scoring 或补充更明确的标题和关键词。
4. 如果是评测 case 过时，先说明原因，再更新 `tests/fixtures/rag_eval_cases.json`。
5. 如果是策略升级，例如接入向量库或 rerank，保留升级前后的门禁报告作为对比证据。

## 面试讲法

这块可以这样讲：

“我没有只说 RAG 能检索，而是加了一个固定评测集和质量门禁。评测集记录 query、期望路径和期望 citation，CLI 会输出 hit@k、recall@k、MRR 和 citation hit rate。进入 CI 时，我用 `--gate` 把这些指标和配置阈值比较，低于阈值就让流水线失败。当前阈值是 MVP 的防退化门槛，后续接入向量库、混合召回和 rerank 后，可以逐步提高阈值，用同一批 case 证明质量真的提升了。”
