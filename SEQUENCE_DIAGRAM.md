# CodeAgent DeepResearch 时序图

## 异步任务与 SSE 进度链路

```mermaid
sequenceDiagram
  autonumber
  actor U as 用户 / 控制台
  participant API as FastAPI CodeAgent 接口
  participant AUTH as JWT / RBAC
  participant DB as PostgreSQL
  participant Q as Redis Streams
  participant W as CodeAgent Worker
  participant G as LangGraph 主工作流
  participant DR as DeepResearch 检索子图
  participant TOOLS as 受控工具运行时
  participant LLM as OpenAI 兼容模型网关

  U->>API: POST /api/v1/code-agent/tasks(query, agent)
  API->>AUTH: 校验 JWT、用户角色和 Agent 权限
  AUTH-->>API: 允许或拒绝
  API->>DB: 创建 codeagent_tasks 记录
  API->>Q: 写入任务消息
  API-->>U: 返回 task_id

  U->>API: GET /api/v1/code-agent/tasks/{task_id}/events/stream
  API->>DB: 回放已有 codeagent_task_events
  DB-->>API: 历史事件
  API-->>U: SSE replay

  Q->>W: Worker 消费任务
  W->>G: run_codeagent_workflow(topic, user_role, agent)
  G->>G: planner 识别 intent、risk、retrieval_scopes、tools
  G->>DB: 写入 intent_recognized 事件
  DB-->>API: 新事件可被 SSE follow
  API-->>U: intent_recognized

  G->>DR: retrieval 调用 DeepResearch 子图
  DR->>DR: initial_search 首轮检索
  DR->>DR: reader 抽取 research_evidence
  DR->>DR: gap_analyzer 计算 evidence_score、gaps、conflicts

  loop 证据不足且未超过 max_rounds
    DR->>DR: replanner 生成聚焦查询
    DR->>DR: next_search 补充检索并去重
    DR->>DR: reader 更新证据
    DR->>DR: gap_analyzer 重新评估
  end

  opt 存在冲突证据
    DR->>DR: conflict_verification_search 验证支持和反驳证据
    DR->>DR: reader / gap_analyzer 更新冲突状态
  end

  DR-->>G: retrieved_context、research_evidence、retrieval_quality
  G->>DB: 写入 context_retrieved 事件
  API-->>U: context_retrieved + research_rounds + evidence_score

  alt retrieval_quality.status 为 insufficient
    G->>DB: 写入 retrieval_gate failed 事件
    API-->>U: failed，披露 gaps / conflicts
  else 检索质量达标
    G->>G: code_analyst 补充符号和调用图
    G->>TOOLS: tool_executor 依据 RBAC 和 Agent Profile 规划或执行工具
    TOOLS-->>G: tool_results / human_confirm_required / permission_denied
    G->>G: reviewer 复核证据、工具失败和 SQL 风险
    G->>LLM: writer 调用模型生成引用化报告
    LLM-->>G: final_report 或本地降级报告
    G->>DB: 写入 completed 事件和任务结果
    API-->>U: answer_generated / completed
  end
```

## 受控工具与只读 SQL 风控链路

```mermaid
sequenceDiagram
  autonumber
  participant G as LangGraph tool_executor
  participant RBAC as 用户级 RBAC
  participant PROF as Agent Profile
  participant REG as 工具注册表
  participant SQL as 只读 SQL 校验器
  participant DB as PostgreSQL
  participant AUDIT as 工具审计日志

  G->>REG: 查询工具定义和风险等级
  REG-->>G: 工具契约、risk_level、auto_execute
  G->>RBAC: resolve_role_tool_access(user_role, agent, tool)
  RBAC->>PROF: 读取 Agent allow / ask / deny
  PROF-->>RBAC: Agent 工具策略
  RBAC-->>G: permission_action 和 requires_human_confirm

  alt permission_action 为 deny
    G->>AUDIT: 记录 permission_denied
    G-->>G: 工具保持阻断
  else 工具为 readonly_sql_query
    G->>SQL: 校验单条 SELECT、禁止注释、追加 LIMIT
    SQL-->>G: 允许或阻断
    opt human_confirmed 为 true 且校验通过
      G->>DB: 执行只读查询
      DB-->>G: rows
      G->>G: 脱敏敏感字段
    end
    G->>AUDIT: 写入风险、输入摘要、输出摘要和状态
  else 低风险工具
    G->>G: 执行日志、API 文档、错误码或工单查询
    G->>AUDIT: 写入工具调用结果
  end
```
