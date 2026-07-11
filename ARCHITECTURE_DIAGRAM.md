# CodeAgent DeepResearch 架构图

```mermaid
flowchart LR
  user["研发 / 运维 / 审计用户"] --> console["React 控制台<br/>frontend/console"]
  user --> apiClient["API / CLI 调用方"]
  console --> api["FastAPI 网关<br/>app/main.py"]
  apiClient --> api

  subgraph API["接口层"]
    api --> authApi["认证接口<br/>/api/v1/auth/login"]
    api --> taskApi["CodeAgent 任务接口<br/>POST /api/v1/code-agent/tasks"]
    api --> eventApi["任务事件接口<br/>events / events/stream"]
    api --> opsApi["健康 / 指标 / 告警接口"]
  end

  subgraph Policy["权限与治理"]
    authApi --> users["用户与 JWT<br/>user_accounts"]
    taskApi --> rbac["用户级 RBAC<br/>config/rbac_policy.json"]
    rbac --> profiles["Agent Profile<br/>opencode.json"]
    profiles --> tools["工具注册表<br/>codeagent_tools.py"]
    tools --> sqlGuard["只读 SQL 风控<br/>SELECT / LIMIT / 脱敏 / 审计"]
  end

  subgraph Runtime["异步任务运行时"]
    taskApi --> dbTasks["PostgreSQL<br/>tasks / events / audits"]
    taskApi --> queue["Redis Streams<br/>任务队列"]
    queue --> worker["CodeAgent Worker"]
    worker --> graph["LangGraph 主工作流"]
    graph --> planner["Planner<br/>PlanStep / 决策 / 阻断"]
    planner --> executor["Executor(ReAct)<br/>Thought / Action / Observation"]
    executor --> planner
    executor --> mcpClient["MCP Tool Gateway<br/>RBAC / ask / deny / trace"]
    planner --> finalizer["Finalizer<br/>复核后生成引用化报告"]
    graph --> dbTasks
    dbTasks --> eventApi
  end

  subgraph Retrieval["DeepResearch 检索子图"]
    mcpClient --> deepTool["deepresearch_retrieval Action"]
    deepTool --> initial["initial_search<br/>首轮广度检索"]
    initial --> reader["reader<br/>抽取结构化证据"]
    reader --> gap["gap_analyzer<br/>证据质量 / 缺口 / 冲突"]
    gap -->|证据不足| replanner["replanner<br/>生成下一轮查询"]
    replanner --> nextSearch["next_search<br/>补充检索并去重"]
    nextSearch --> reader
    gap -->|发现冲突| conflict["conflict_verification_search<br/>冲突验证"]
    conflict --> reader
    gap -->|达标或到达上限| complete["complete<br/>返回质量字段"]
  end

  subgraph Knowledge["本地知识与代码证据"]
    mcpClient --> repoDocs["README.md / docs / ops"]
    mcpClient --> repoCode["app / alembic / tests"]
    mcpClient --> codeIndex["Python AST 代码索引"]
    repoCode --> codeIndex
  end

  subgraph Model["模型网关"]
    finalizer --> gateway["OpenAI-compatible 网关<br/>model_gateway.py / qwen_client.py"]
    gateway --> llm["Qwen / vLLM / 兼容模型服务"]
    gateway --> fallback["本地降级报告"]
  end

  subgraph Observability["可观测与交付门禁"]
    worker --> metrics["Prometheus 指标"]
    opsApi --> metrics
    metrics --> grafana["Grafana Dashboard"]
    metrics --> alerts["Alertmanager 告警"]
    deepTool --> ragGate["RAG 质量门禁<br/>config/rag_quality_gate.json"]
    rbac --> qualityChecks["运行质量检查<br/>RBAC / MCP / Model Governance"]
    gateway --> qualityChecks
    ragGate --> qualityChecks
  end
```
