# CodeAgent 运维手册

## 本地启动

```bash
docker compose up --build
```

启动后检查：

```bash
curl http://localhost:8000/api/v1/health
curl http://localhost:8000/metrics
```

## 登录

```bash
curl -X POST http://localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d "{\"username\":\"admin\",\"password\":\"admin123456\"}"
```

生产环境不能使用默认账号。`APP_ENV=production` 时系统会拒绝默认密钥和默认演示凭据。

## 入队一个任务

```bash
curl -X POST http://localhost:8000/api/v1/code-agent/tasks \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  -d "{\"query\":\"接口 /api/v1/code-agent/tasks 报错 422，帮我排查\"}"
```

查询任务：

```bash
curl http://localhost:8000/api/v1/code-agent/tasks/${TASK_ID} \
  -H "Authorization: Bearer ${TOKEN}"
```

## 常用排查

### API 5xx

检查：

- API 日志中的 `trace_id`。
- PostgreSQL 是否可连接。
- Redis 是否可连接。
- `/metrics` 中 HTTP 错误和延迟。
- `codeagent_task_status_total` 是否有大量 failed。

### 任务积压

检查指标：

- `codeagent_task_stream_length`
- `codeagent_task_stream_pending_total`
- `codeagent_task_retry_schedule_total`
- `codeagent_task_status_total{status="queued"}`

处理方向：

- 查看 Worker 是否运行。
- 查看 Redis consumer group pending 消息。
- 检查任务是否在等待重试。
- 增加 Worker 副本或降低单任务耗时。

### DLQ 非空

查看 DLQ 数量：

```bash
curl http://localhost:8000/metrics | grep codeagent_task_dlq_total
```

列出记录：

```bash
docker compose exec api python -m app.cli.replay_dlq --limit 20
```

修复根因后重放：

```bash
docker compose exec api python -m app.cli.replay_dlq --entry-id "${ENTRY_ID}" --delete-after-replay
```

### SQL 工具被阻断

常见原因：

- 非 SELECT 语句。
- 多条 SQL。
- 包含 DML/DDL/Admin 关键字。
- 包含 SQL 注释。
- 执行接口未传 `human_confirmed=true`。

处理方式：

- 使用 `readonly-sql/validate` 先查看阻断原因。
- 确认业务确实只需要只读查询。
- 对写操作走人工变更流程，不通过 Agent 自动执行。

生产环境的建号、`GRANT SELECT`、写入失败验证和密码轮换步骤见
[CodeAgent 只读数据库边界 Runbook](runbook-readonly-database.md)。应用层 SQL 扫描只是 Border Guard；
`READONLY_DATABASE_URL` 的专用角色权限和 `SET TRANSACTION READ ONLY` 才是数据库侧物理边界。

### Qwen 不可用

系统应继续返回本地降级报告。检查：

- `GET /api/v1/code-agent/llm/status`
- `MODEL_API_KEY` 或 `QWEN_API_KEY`
- `MODEL_BASE_URL`
- `MODEL_CHAT_MODEL`
- `QWEN_ENABLE_WRITER`
- API 超时和重试配置

### 远端 vLLM 模型服务

CodeAgent 通过通用 OpenAI-compatible 模型网关调用模型。后续如果模型部署在其他机器，可以在 `.env` 中配置：

```env
MODEL_PROVIDER=vllm
MODEL_API_KEY=replace-with-vllm-api-key
MODEL_BASE_URL=http://model-gateway.internal:8000/v1
MODEL_CHAT_MODEL=Qwen/Qwen3-8B-Instruct
MODEL_EMBEDDING_MODEL=Qwen/Qwen3-Embedding-0.6B
MODEL_RERANK_MODEL=Qwen/Qwen3-Reranker-0.6B
MODEL_ENABLE_EMBEDDINGS=false
MODEL_ENABLE_RERANK=false
QWEN_API_KEY=
QWEN_ENABLE_WRITER=true
```

检查步骤：

```bash
curl http://localhost:8000/api/v1/code-agent/llm/status \
  -H "Authorization: Bearer ${TOKEN}"
```

当前实际接入工作流的是直接问答和 Planner 最终报告生成阶段的 chat completion。embedding 和 rerank 客户端接口已经预留，默认关闭；接入真实检索链路前不要打开。

## 生产启动检查

生产前确认：

- `JWT_SECRET_KEY` 已替换且长度充足。
- `POSTGRES_PASSWORD` 已替换。
- `ALERT_WEBHOOK_TOKEN` 已替换。
- 默认 `admin/admin123456` 不再可用。
- 模型生成功能开启时必须配置 `MODEL_API_KEY` 或 `QWEN_API_KEY`。
- `READONLY_DATABASE_URL` 使用专用 PostgreSQL 只读角色，且已完成查询成功、DML/DDL/TEMP 失败验收。
- PostgreSQL 和 Redis 保留常规备份恢复方案；当前项目门禁以 DeepResearch 检索质量、RBAC、只读 SQL 安全和模型治理为主。
- Prometheus/Grafana/Alertmanager 已接入目标环境。
- Worker 副本数和重试参数符合任务量。
