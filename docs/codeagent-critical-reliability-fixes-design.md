# CodeAgent 严重可靠性问题修复设计

日期：2026-07-11

## 目标

在不扩展到 Outbox、长期归档和完整审批平台的前提下，修复六类已经确认的严重问题：人工确认被误判为失败、重试事件冲突、长任务重复执行、SSE 长连接资源占用、MCP 队列无背压，以及仓库检索工具的沙盒与资源边界不足。

## 范围

本次包含：

- 将 `human_confirm_required` 保存为 `waiting_confirmation`，不进入自动重试。
- 为每次工作流执行记录 `attempt`，并生成任务级全局事件序号。
- 使用 `lease_owner` 和 `lease_expires_at` 实现 Worker 原子抢占与心跳续租。
- 将任务事件 SSE 改为异步等待与短生命周期数据库 Session。
- 为 MCP Client 增加有界队列、内部调用超时和超载失败语义。
- 为 Grep/源码读取增加真实路径校验、符号链接拒绝、文件大小限制、流式读取和安全字面量匹配。
- 创建个人 Skill `explaining-auditing-agent-backends`，固化代码讲解与白盒审计双模式工作流。

本次不包含：

- Transactional Outbox。
- PostgreSQL 事件分区和历史归档。
- Redis Stream 长期保留策略。
- 独立审批服务和审批凭证。
- 非严重项，例如请求 `context` 落库和 `VARCHAR(300)` 契约修正。

## 当前根因

### 人工确认状态

工作流以 `human_confirm_required` 正常结束，但 Worker 只识别 `completed`，因此将暂停状态转换为异常并进入重试。

### 重试事件冲突

每次工作流都从 `sequence=1` 开始，而数据库只按 `(task_id, sequence)` 去重。重试产生的新事件会复用旧事件，临时 `failed` 还会让 SSE 提前终止。

### 长任务重复执行

任务进入 `running` 后没有心跳。事件落库不会刷新任务时间戳，其他 Worker 会把仍在运行的长任务当作僵死任务重新入队。

### SSE 资源占用

同步 SSE 生成器捕获请求级 SQLAlchemy Session，并通过 `time.sleep()` 持续轮询，长时间占用数据库事务和线程池线程。

### MCP 队列无背压

MCP Client 使用无限队列。调用方超时不会取消后台 `session.call_tool()`；一个卡死调用会阻塞后续请求并使队列持续增长。

### 仓库工具边界不足

Grep 先收集全部文件路径，再应用扫描上限；没有单文件大小限制；用户输入会直接编译为正则；仓库内符号链接可能指向仓库外文件。

## 设计

### 1. 工作流执行结果

Worker 内部使用显式结果类型：

```python
class WorkflowOutcome(TypedDict):
    status: Literal["completed", "waiting_confirmation"]
    result: dict[str, object]
```

`human_confirm_required` 返回 `waiting_confirmation`。Worker 更新任务状态并确认当前 Redis 消息，不重试、不写最终失败事件。后续审批恢复接口不在本次范围内；现有任务将保持可观察的等待状态。

### 2. Attempt 与事件序号

数据库新增 `attempt` 字段到 `codeagent_task_events`，并将唯一约束改为 `(task_id, attempt, workflow_sequence)`。同时保留全局 `sequence` 用于现有 SSE `after_sequence` 协议：

```text
global_sequence = previous_max_sequence + workflow_sequence
```

工作流尝试中的失败保存为 `attempt_failed`。只有 Worker 判断超过最大重试次数后，才追加最终 `failed` 事件。

### 3. Worker 租约

`codeagent_tasks` 新增：

- `lease_owner: VARCHAR(160) NULL`
- `lease_expires_at: TIMESTAMP WITH TIME ZONE NULL`

Worker 使用条件 UPDATE 原子抢占任务。每个工作流事件后续租；续租失败表示租约已丢失，当前 Worker 必须停止提交后续状态。恢复任务只查询租约已过期的 `running` 任务。

任务成功、等待确认、最终失败时清空租约字段。

### 4. SSE 轮询

SSE 路由改为 `async def` 和异步生成器：

- 鉴权结果使用脱离数据库 Session 的用户快照。
- 每次查询通过短生命周期 `SessionLocal()` 完成。
- 同步数据库查询放入 `anyio.to_thread.run_sync()`。
- 等待使用 `asyncio.sleep()`。
- 保持现有 `after_sequence`、`completed` 和 `failed` 客户端协议。

### 5. MCP 调用治理

MCP Client 使用固定容量队列。队列已满时返回 `MCPOverloaded`，不阻塞调用线程。后台 `session.call_tool()` 使用 `asyncio.wait_for()`；内部超时必须短于调用方 Future 超时。调用方超时后取消 Future，后台不得再向已取消 Future 写结果。

关闭流程只在后台调用已经受超时约束的前提下执行，避免遗留无法回收的 stdio 会话。

### 6. 仓库检索沙盒

文件枚举改为生成器，并按以下顺序检查：

1. 达到 `MAX_SCAN_FILES` 时立即停止枚举。
2. 跳过符号链接和非目标扩展名。
3. `resolve(strict=True)` 后验证仍位于 `REPO_ROOT`。
4. 跳过超过 `MAX_FILE_BYTES` 的文件。
5. 逐行读取，不使用 `read_text().splitlines()`。

默认搜索语义改为字面量匹配，即 `re.escape(user_pattern)`。本次不提供不可信正则执行能力。

## 数据库迁移

新增一份 Alembic 迁移：

- `codeagent_tasks.lease_owner`
- `codeagent_tasks.lease_expires_at`
- `codeagent_task_events.attempt`
- `codeagent_task_events.workflow_sequence`
- 删除旧唯一约束 `uq_codeagent_task_events_task_sequence`
- 新建唯一约束 `(task_id, attempt, workflow_sequence)`
- 保留并索引 `(task_id, sequence)`，继续支持 SSE 顺序读取

SQLite 测试环境同步使用 SQLAlchemy 模型建表。

## 错误语义

| 场景 | 任务状态 | 事件 | 是否自动重试 |
|---|---|---|---|
| 等待人工确认 | `waiting_confirmation` | `human_confirm_required` | 否 |
| 单次执行失败且还有额度 | `queued` | `attempt_failed` | 是 |
| 超过最大重试次数 | `failed` | `failed` | 否 |
| MCP 队列已满 | 由 Planner 处理失败观测 | `mcp_tool_call_completed` | 依现有工作流结果 |
| Worker 丢失租约 | 不覆盖新 Worker 状态 | Worker 日志/指标 | 否 |

## 测试设计

每项修改遵循 RED-GREEN-REFACTOR：

1. Worker 测试：`human_confirm_required` 后任务进入等待状态且不调度重试。
2. 事件测试：两个 Attempt 的局部序号均为 1 时，数据库保留两条不同事件，全局序号递增。
3. 重试测试：`attempt_failed` 不终止 SSE，最终 `failed` 才终止。
4. 租约测试：只有一个 Worker 能抢占；心跳续租；旧 Worker 丢失租约后不能写终态。
5. SSE 测试：等待使用异步生成器；轮询 Session 在每批查询后关闭。
6. MCP 测试：队列满立即失败；卡死 Tool 被内部超时取消；取消 Future 不产生非法状态写入。
7. 沙盒测试：拒绝仓库外符号链接；跳过超大文件；恶意正则字符串按字面量处理。
8. 回归测试：现有 Planner/Executor、SSE、RBAC、MCP Registry 和任务恢复测试保持通过。

## 个人 Skill

Skill 名称为 `explaining-auditing-agent-backends`，安装到：

```text
C:\Users\10039\.codex\skills\explaining-auditing-agent-backends
```

Skill 使用双模式自动路由：

- **代码讲解模式**：当用户要求讲解、梳理、快速熟悉、阅读入口、追踪调用链或解释依赖关系时启用。
- **代码审计模式**：当用户要求审计、找 Bug、分析并发/内存/性能、检查沙盒或 MCP 鲁棒性时启用。
- **组合模式**：用户同时要求讲解和审计时，先输出代码全局视图和核心链路，再输出逐 Bug 审计结果。

讲解模式不强制附带 Bug 审计，审计模式也不重复冗长的项目介绍。两种模式都必须先读取真实代码并基于入口、调用接口和状态边界给出证据。

代码讲解模式固定覆盖：

1. 项目定位与当前文件职责。
2. 启动时初始化的组件。
3. 从入口到落库/外部调用的步骤链。
4. 文件之间的依赖关系和核心接口。
5. 数据状态、队列、缓存和持久化边界。
6. 推荐阅读顺序与容易误解的地方。

默认使用中文讲解，先用通俗故事说明整体流程，再保留必要的类名、函数名、路由和协议字段。对于资深开发者请求，可压缩通俗说明并增加并发、事务和边界细节。

审计模式触发词覆盖代码审计、资源堆积、周期任务、内存暴涨、沙盒逃逸、异步状态机、Redis Streams、MCP、DeepResearch、超时与非法输入。Skill 主体保持简洁，包含：

- 从入口到外部边界的数据流追踪方法。
- 四类强制审计维度。
- “证据、触发条件、后果、修复、验证”审计流程。
- 用户指定的逐 Bug 输出结构。
- 一个 Python Agent 后端讲解与审计组合示例。

同时生成 `agents/openai.yaml`，并使用 Skill Creator 的 `quick_validate.py` 校验。

## 完成标准

- 新增失败测试均先证明旧实现存在问题。
- 六类严重问题的定向测试全部通过。
- 完整后端测试无新增失败。
- Alembic upgrade/downgrade smoke test 通过。
- Skill 目录通过 `quick_validate.py`。
- Skill 输出契约测试覆盖四类审计维度和固定 Bug 模板。
