# opencode 风格 Agent Profile 改造

本项目借鉴 opencode 的项目配置、Agent Profile 和工具权限模型，为动态 Agent Runtime 提供服务端可验证的能力边界。Profile 约束的是工具权限，不只是提示词风格。

## 配置入口

根目录 `opencode.json` 是当前项目的 Agent 配置入口，结构包括：

- `schema`：当前为 `codeagent.opencode.v1`。
- `default_agent`：默认使用 `general`。
- `instructions`：全局工程回答约束。
- `mcp`：当前启用 `codeagent-tools` stdio MCP 服务，用于把 DeepResearch 检索、知识库检索、代码索引、日志、工单和只读 SQL 等工具统一暴露给 Agent。
  CodeAgent Runtime 只通过 `ToolPolicyGateway -> app/services/codeagent_mcp_client.py` 调用这个服务；本地工具函数只允许作为 MCP server 的内部实现存在。
- `agents`：不同 Agent Profile 的说明、模型和工具权限。

## 权限语义

工具权限使用三种动作：

- `allow`：允许自动执行，适合代码检索、API 文档、错误码查询等低风险工具。
- `ask`：需要人工确认，适合日志、工单、只读 SQL 等中高风险工具。
- `deny`：直接阻断，适合当前 Agent 不应该触碰的工具。

这个设计的重点是让 Agent 可以用工具，但不能无限制地用工具。工具边界由 Agent Profile 决定，而不是由模型自由决定。

用户是谁、属于哪个角色，则由 [用户级 RBAC 策略](rbac-policy.md) 再做一层限制。真实执行时应该把 RBAC policy 和 Agent Profile 叠加，任意一侧 `deny` 就阻断，任意一侧 `ask` 就要求人工确认，两侧都 `allow` 才能自动执行。

## 当前 Profile

- `general`：通用工程助手，低风险检索自动执行，中高风险工具需要确认。
- `debugger`：接口报错和线上问题排查助手，可自动查代码、文档和错误码，日志和工单需要确认。
- `reviewer`：只读代码审查助手，只允许代码、文档、规范和调用图检索，阻断日志和 SQL。
- `sql_analyst`：只读 SQL 分析助手，允许表结构查询，SQL 执行必须确认。

## 后端落地

- `app/services/opencode_agent_config.py`：加载 `opencode.json`，解析 Agent Profile，计算工具权限。
- `app/services/codeagent_agent_runtime.py`：在 `dynamic-agent-v1` 决策、工具请求、checkpoint 和公开事件中保持 active agent 边界。
- `app/services/codeagent_tool_gateway.py`：在每次 MCP 执行前叠加 RBAC、Agent Profile、permission tags、风险等级和 Ledger 状态，生成可审计 Observation。
- `app/services/codeagent_mcp_client.py`：唯一工具执行出口，Runtime 不直接调用本地 RAG、代码、日志、SQL 或 Sandbox helper。
- `app/api/routes/code_agent.py`：任务提交和流式执行支持 `agent` 参数，并新增 `/api/v1/code-agent/agents`。
- `app/db/models.py`：`codeagent_tasks.agent_name` 保存异步任务选择的 Agent，Worker 重放时仍使用同一个权限边界。

## 面试讲法

可以这样讲：

“我参考 opencode 的思路，把动态 Agent 的能力做成可配置 Profile。模型可以决定下一步查什么，但 ToolPolicyGateway 会把用户 RBAC、Profile、permission tags 和风险等级取交集。比如 debugger 可以查错误码，日志要确认；reviewer 只能做只读代码审查；sql_analyst 的 readonly SQL 必须 ask。这样动态性留在推理层，授权和副作用仍由服务端状态机决定。”
