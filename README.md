# CodeAgent DeepResearch 工作流后端

CodeAgent 是一个本地优先的研发智能助手后端。当前版本保留 API、任务队列、SSE、工具治理和控制台结构，核心执行切换为 `Planner -> Executor(ReAct) -> Planner`：Planner 拆解 PlanStep，Executor 只通过 MCP 工具执行 `Thought -> Action -> Observation`，Planner 汇总 ExecutorReport 后生成证据驱动的最终报告。

## 核心能力

- LangGraph 主工作流：`planner -> executor_react -> planner`，Executor 对每个 PlanStep 执行 `Thought -> Action -> Observation`。
- DeepResearch 检索子图：`initial_search -> reader -> gap_analyzer -> replanner/next_search -> conflict_verification_search -> complete`。
- 证据质量门控：返回 `research_evidence`、`research_rounds`、`evidence_score`、`gaps`、`conflicts` 和 `retrieval_quality`。
- 本地 RAG：检索 `app/`、`docs/`、`README.md`、运维配置和代码索引，保留离线 RAG 质量评估。
- 代码索引：基于 Python AST 提取函数、类、FastAPI 路由和调用关系。
- 受控工具：通过 Agent Profile 和工具注册表控制 `allow`、`ask`、`deny`。
- SQL 风控：只允许单条只读 `SELECT`，带 LIMIT、脱敏和审计。
- SSE 事件流：异步任务可回放并持续 follow 工作流事件。
- React 控制台：`frontend/console` 构建后由 FastAPI 托管到 `/console/`。

## 主链路

```text
User / Console
  -> FastAPI API Gateway
  -> PostgreSQL tasks/events/audits
  -> Redis Streams task queue
  -> Worker
  -> LangGraph main workflow
  -> Planner / Executor(ReAct)
  -> MCP tools: DeepResearch / Code index / Controlled runtime tools
  -> Evidence-grounded report
  -> Prometheus / Grafana / Alertmanager
```

## 关键文档

- [架构图](ARCHITECTURE_DIAGRAM.md)
- [时序图](SEQUENCE_DIAGRAM.md)
- [架构说明](docs/codeagent-architecture.md)
- [API 参考](docs/api-reference.md)
- [RAG 检索](docs/codeagent-rag-retrieval.md)
- [RAG 质量门禁](docs/rag-quality-gate.md)
- [代码索引](docs/codeagent-code-index.md)
- [opencode 风格 Agent Profile](docs/opencode-agent-profiles.md)
- [用户级 RBAC 策略](docs/rbac-policy.md)
- [模型网关与 Qwen 集成](docs/model-gateway-qwen.md)
- [模型治理策略](docs/model-governance.md)
- [运维手册](docs/runbook.md)

## 本地运行

复制默认环境变量：

```bash
cp .env.example .env
```

启动整套服务：

```bash
docker compose up --build
```

常用入口：

- API 健康检查：`GET http://localhost:8000/api/v1/health`
- Prometheus 指标：`GET http://localhost:8000/metrics`
- 控制台：`http://localhost:8000/console`
- 进展页：`http://localhost:8000/console/progress.html`

如果修改控制台前端：

```bash
cd frontend/console
npm install
npm run build
```

## 演示流程

1. 登录获取 JWT。
2. 在控制台提交异步任务。
3. Worker 消费 Redis Streams 任务并执行 LangGraph 工作流。
4. Planner 创建 PlanStep 后派发给 Executor，Executor 通过 ReAct 循环调用 MCP 工具并返回 ExecutorReport。
5. 通过 `/api/v1/code-agent/tasks/{task_id}/events/stream` 查看实时 SSE 事件。
6. 查询任务详情，查看 plan、findings、retrieval_quality、tool_results、review 和 final_report。

## 常用命令

运行本地 RAG baseline：

```bash
python -m app.cli.evaluate_rag --top-k 5 --pretty
```

运行 RAG 质量门禁：

```bash
python -m app.cli.evaluate_rag --top-k 5 --gate --thresholds config/rag_quality_gate.json
```

创建或更新运维账号：

```bash
python -m app.cli.create_user --username operator --role operator --update-existing
```

查看死信队列：

```bash
python -m app.cli.replay_dlq --limit 20
```

## 测试

使用仓库虚拟环境运行完整测试：

```powershell
New-Item -ItemType Directory -Force .tmp\pytest | Out-Null
$tmp = (Resolve-Path .tmp\pytest).Path
$env:TEMP=$tmp
$env:TMP=$tmp
.\.venv\Scripts\python.exe -m pytest --basetemp .tmp\pytest-run -q
```

项目内 `.tmp/` 用来绕开 Windows 用户临时目录权限问题。

## 当前边界

当前仓库保留核心研发助手链路、DeepResearch 多轮检索、RAG baseline、代码索引、受控工具、SQL 风控、异步任务、SSE 回放、RBAC、模型网关、审计和监控。早期商业化试点交付包、readiness 证据文档和对应测试脚本已经清理，只保留对当前主链路有直接价值的关键资料。
