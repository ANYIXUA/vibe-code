# CodeAgent 架构说明

本文描述 `dynamic-agent-v1` 切换完成后的唯一生产架构。核心原则是：模型可以动态决策，但不能动态扩大权限；业务状态、工具状态和确认状态均由服务端持久化状态机决定。

## 分层与模块

### 1. API 与控制面

- `app/api/routes/code_agent.py`：创建/查询任务、事件回放/WebSocket、确认接口和只读 SQL 辅助接口。
- `app/db/models.py`：任务、事件、`CodeAgentToolCall`、checkpoint、审计 outbox 等持久化模型；`CURRENT_RUNTIME_VERSION` 是唯一新任务版本。
- `app/services/codeagent_queue.py`：Redis Streams 入队、消费、重试、恢复与 DLQ。
- `app/workers/codeagent_worker.py`：按任务持久化事件，区分等待确认、可重试失败和终态。

PostgreSQL 是事实源，Redis 是调度介质。Redis 消息丢失或重复都不能改变 Ledger 中已确定的工具状态。

### 2. Agent Runtime

`app/services/codeagent_agent_runtime.py` 只执行 `dynamic-agent-v1`：

1. 构造有预算的上下文和 MCP tool schema。
2. 请求模型返回结构化 `call_tool` 或 `finish`。
3. 校验输出、重复 call id/参数指纹、轮次和时限。
4. `call_tool` 交给 `ToolPolicyGateway`，把 Observation 再送回模型。
5. `finish` 先交给 Verifier；只有证据门禁通过才发出 `answer_generated` 和 `completed`。

人工确认恢复不依赖模型重放：Runtime 从 checkpoint 和 Ledger 读取 canonical 工具调用，以原始参数执行一次，恢复标准 tool messages 后继续下一轮。确定性的 Sandbox 参数/边界错误会形成非重试终态；只有基础设施类失败可进入 Worker 重试策略。

Runtime 不包含手写模板 action，也不调用检索、代码、日志、SQL 或文件 helper。旧固定工作流模块已删除；旧版本请求返回 `unsupported_runtime_version`。

### 3. ToolPolicyGateway

`app/services/codeagent_tool_gateway.py` 是所有工具调用的硬边界，顺序为：

1. 校验 envelope、工具注册和 JSON Schema。
2. 核对 task/session/tenant/user/permission tags 边界。
3. 计算角色、Agent Profile、domain 和 risk 的 `allow/ask/deny`。
4. 创建或读取 canonical `tool_call_id` Ledger，并写调用前审计 outbox。
5. `deny` 直接终止；`ask` 持久化等待状态和 checkpoint；`allow` 才进入 MCP。
6. 完成后以期望状态迁移 Ledger，并异步写结果审计。

因此确认动作不是一次新的工具调用。批准请求必须匹配任务边界、Ledger 状态、token 哈希和过期时间；成功后 token 立即销毁并重新入队。重复提交返回冲突，不会二次执行。

### 4. Ledger 与 AuditOutbox

- `app/services/codeagent_tool_call_store.py`：用 `(tenant_id, task_id, tool_call_id)` 唯一标识一次调用，以 CAS 风格状态迁移抵抗重复消息与并发确认。
- `app/services/codeagent_audit_outbox.py`：Gateway 同事务写 outbox，worker 异步批量落入工具审计表；高频只读调用不在同步路径等待 PostgreSQL audit INSERT。

审计 payload 只保存脱敏摘要、policy version、risk、decision、状态和耗时，不保存 confirmation token、密钥或隐藏推理。

### 5. MCP 边界

- `app/services/codeagent_mcp_client.py`：Runtime/Gateway 的唯一工具执行出口。
- `app/mcp/codeagent_server.py`：独立 stdio MCP server。
- `app/services/codeagent_mcp_tools.py`：tool schema、风险等级、参数边界和结果截断。

DeepResearch 子图、RAG、代码索引、日志、工单、只读 SQL 和 coding tools 都是 MCP server 内部实现。SQL 字符串扫描只是边界防护；生产查询还必须使用数据库层只读账号/Read-Only Session。

### 6. Sandbox coding tools

`codeagent_sandbox.py` 只定义 provider 契约、lease 编排与分级截断；`codeagent_sandbox_providers.py` 实现 Local/Docker，`codeagent_sandbox_paths.py` 统一虚拟路径，`codeagent_sandbox_transfer.py` 负责分块原子传输。工具层不判断 backend 类型，也不直接读写宿主目录。

- 根任务的 `sandbox_binding_id` 等于自身 task id；`POST /tasks/{id}/fork` 创建的全部后代继承该 binding。`SandboxLeaseManager` 首次工具调用才 acquire，相同 binding 共享 session、工作区和可重入锁，不同 binding 相互隔离。
- Gateway 在公共 schema 校验后从数据库注入可信 task/parent/binding/tenant context。内部字段在进入 Ledger、AuditOutbox 和模型 Observation 前移除，客户端不能伪造 binding。
- `/mnt/user-data` 是唯一可写根；`/mnt/skills` 只读。旧相对路径兼容映射到 `/mnt/user-data`，响应和 citation 始终返回规范虚拟路径。
- 路径层拒绝宿主绝对路径、父目录逃逸、盘符、UNC、设备名、NUL、尾随点/空格、敏感文件和 symlink/junction 穿越。
- Docker provider 使用长生命周期容器，并强制禁网、非 root、只读 rootfs、capabilities 全丢弃、`no-new-privileges`、PID/CPU/内存/时间限额及两张最小 mount。
- 大文件写入按 bounded base64 chunk 经 stdin 传输，用 BusyBox 兼容命令校验 byte count/SHA-256 后原子替换；中途失败保留原文件。
- 命令输出在中部截断，保留 head/tail；`read_file` 只截断请求起点后的尾部，并返回 `next_line_start`。MCP/Observation 上限保留为最终保险。
- MCP client 把绝对 call deadline 作为内部字段传入沙箱，command timeout 使用 cold acquire 后的剩余预算并固定预留 15 秒清理；输出通过持续 drain 的有界 head/tail 缓冲区流式摘要，超过硬上限会终止进程。
- idle TTL 只释放 provider session/container，不删除 binding 工作区；恢复或后续 fork 会重新 acquire 并看到既有修改。

Gateway 参数扫描不能替代这层物理隔离。生产打开写入/执行工具时，Docker provider 与 per-task isolated workspace 是强制条件。E2B/K8s 后端只需实现并注册 `SandboxProvider`，无需修改工具层。

### 7. Verifier

`app/services/codeagent_verifier.py`、`codeagent_context.py` 和 `codeagent_semantic_judge.py` 负责完成门禁：

- 工具事实必须对应成功 Observation，引用必须指向已观察证据。
- 修改任务必须具备成功 patch、diff 和 test/build 证据，失败或缺失时要求下一步而非生成成功结论。
- 业务事实和关键披露使用稳定断言；自然语言不做整段字符串快照，也不被忽略，可由进程内语义 Judge 评估 groundedness、contradiction 与 disclosure。

语义 Judge 不可用时会显式记录 `semantic_judge_unavailable`，确定性门禁仍生效。

### 8. 事件与控制台

事件按任务 sequence 持久化并经 WebSocket 回放。主顺序包括：

```text
workflow_started -> dynamic_loop_started -> model_decision
-> tool_call_started -> tool_policy_decided
-> tool_call_completed | checkpoint_saved -> human_confirm_required
-> checkpoint_resumed
-> verification_passed -> answer_generated -> completed
```

控制台把事件转成公开状态：分析、调用工具、等待确认、修改、验证、完成或失败。确认卡只展示工具、风险、理由、脱敏参数与过期时间；token 仅保留在私有请求状态，不进入时间线或 DOM 文本。

## 安全不变量

1. 新任务只有 `dynamic-agent-v1`，无旧 Runtime fallback。
2. 工具调用不能绕过 `ToolPolicyGateway -> MCP Client`。
3. `ask` 必须在等待前持久化 Ledger、审计决策和 checkpoint。
4. 同一 `tool_call_id` 至多产生一次 MCP 副作用。
5. waiting confirmation 不是失败，不进入 retry/DLQ。
6. 工具结果、事件和控制台均不得泄露 token、密钥或隐藏推理。
7. Coding mutation 只能发生在隔离工作区和受限 Sandbox。
8. 父任务与 fork 后代只能继承服务端持久化的 sandbox binding，不能由请求覆盖。

## 发布准入

- Golden 自动化业务场景覆盖率 `>= 80%`，P0 `= 100%`，真实网络访问为零。
- 后端全量测试、迁移 upgrade/downgrade、前端构建通过。
- PostgreSQL + Redis + API + Worker 实际异步验收覆盖成功、deny、ask/approve、ask/reject、恢复和重复提交。
- 审核确认所有 active source/doc 不再引用已删除的固定工作流，并确认工具路径没有 Gateway bypass。
