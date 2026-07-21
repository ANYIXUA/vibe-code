# 模型网关与 Qwen 集成

代码库包含通用 OpenAI-compatible 模型网关和 Qwen 兼容封装。模型服务是增强能力，不是核心链路的硬依赖；未配置模型密钥时，CodeAgent 仍可完成本地检索、代码索引、受控工具规划、风险复核和降级报告生成。

## 配置项

- `MODEL_PROVIDER`
- `MODEL_API_KEY`
- `MODEL_BASE_URL`
- `MODEL_CHAT_MODEL`
- `MODEL_EMBEDDING_MODEL`
- `MODEL_RERANK_MODEL`
- `MODEL_CHAT_PATH`
- `MODEL_EMBEDDINGS_PATH`
- `MODEL_RERANK_PATH`
- `MODEL_ENABLE_EMBEDDINGS`
- `MODEL_ENABLE_RERANK`
- `MODEL_PROMPT_REDACTION`
- `MODEL_MAX_PROMPT_TOKENS`
- `MODEL_DAILY_TOKEN_BUDGET`
- `MODEL_MONTHLY_COST_BUDGET`
- `MODEL_CIRCUIT_BREAKER_ENABLED`
- `MODEL_FALLBACK_ENABLED`
- `MODEL_AUDIT_ENABLED`
- `QWEN_API_KEY`
- `QWEN_BASE_URL`
- `QWEN_MODEL`
- `QWEN_EMBEDDING_MODEL`
- `QWEN_RERANK_MODEL`
- `QWEN_ENABLE_INTENT_ROUTER`
- `QWEN_ENABLE_QUERY_REWRITE`
- `QWEN_ENABLE_WRITER`
- `QWEN_ENABLE_CODE_ANALYST`
- `QWEN_ENABLE_REVIEWER`
- `QWEN_ENABLE_TEXT2SQL`

## 当前策略

- `MODEL_*` 是通用 OpenAI-compatible 模型网关配置，优先级高于旧的 `QWEN_*` 配置。
- 旧的 `QWEN_*` 配置继续保留，用于 DashScope 或历史配置兼容。
- 未配置 `MODEL_API_KEY` / `QWEN_API_KEY` 或最终答案生成关闭时，工作流使用本地降级报告。
- 生产模式如果启用了任一模型生成能力但没有配置 API key，服务启动会失败。
- 当前只在直接问答和 Planner 最终报告生成阶段调用 chat completion。
- 知识 scope 的有效检索链路是 `RAG POST /query -> embedding -> PostgreSQL/pgvector + BM25 -> cross-encoder rerank`；代码 scope 继续使用 `vibe-code` 本地代码索引。`MODEL_ENABLE_EMBEDDINGS` 和 `MODEL_ENABLE_RERANK` 不代表本地代码命中经过了向量召回或重排。
- RAG 不可用且 `RAG_NODE_FAIL_OPEN=true` 时，工作流退回本地关键词检索，用户回复必须显示固定的 `[检索降级]` 前缀；健康 RAG 请求不得带该前缀。
- 模型治理策略已抽象为配置门禁，覆盖脱敏、token 上限、预算、熔断、审计和降级。详细说明见 [模型治理策略](model-governance.md)。

## vLLM 接入示例

```env
MODEL_PROVIDER=vllm
MODEL_API_KEY=replace-with-vllm-api-key
MODEL_BASE_URL=http://model-gateway.internal:8000/v1
MODEL_CHAT_MODEL=Qwen/Qwen3-8B-Instruct
MODEL_EMBEDDING_MODEL=Qwen/Qwen3-Embedding-0.6B
MODEL_RERANK_MODEL=Qwen/Qwen3-Reranker-0.6B
MODEL_ENABLE_EMBEDDINGS=false
MODEL_ENABLE_RERANK=false
MODEL_PROMPT_REDACTION=strict
MODEL_MAX_PROMPT_TOKENS=6000
MODEL_DAILY_TOKEN_BUDGET=500000
MODEL_MONTHLY_COST_BUDGET=1000
MODEL_CIRCUIT_BREAKER_ENABLED=true
MODEL_FALLBACK_ENABLED=true
MODEL_AUDIT_ENABLED=true
QWEN_API_KEY=
QWEN_ENABLE_WRITER=true
```

`MODEL_RERANK_PATH` 仅用于通用模型网关兼容；当前知识检索的 cross-encoder 由独立 RAG 服务拥有并通过 `/query` trace 暴露。

## 生产前仍需增强

- 将 `MODEL_PROMPT_REDACTION=strict` 进一步接入实际 prompt 清洗实现。
- 租户/团队级调用隔离。
- 模型调用审计落库，包括调用节点、用户、任务、输入摘要和输出摘要。
- token 用量指标、延迟指标和错误率指标的可视化看板。
- Qwen 超时、重试和 API 错误的 mock 测试。
- 明确哪些工作流节点允许调用模型。
- 对 Text-to-SQL 能力增加更严格的人工确认和 SQL 风险评估。
- 为外部 RAG 的 embedding、混合召回和 cross-encoder trace 增加持续验收与告警。
