# AgentLoop 改造验证记录

日期：2026-10-13。

三项改造已同步到 `D:/AgentAIProgect/vibe-code`：每轮 checkpoint、业务幂等凭证与只读补偿查询、执行事实原子提交及任务投递 Outbox。原有 12 个已修改的部署/配置/测试文件逐一校验 SHA-256，内容保持不变；原有未跟踪文件未覆盖。

| 验证范围 | 结果 |
| --- | --- |
| 隔离工作区完整 pytest，含审查修复 | 797 passed / 4 skipped，50.22 秒 |
| 主目录完整 pytest，Docker 重启前 | 805 passed / 4 skipped，58.17 秒 |
| 主目录完整 pytest，Docker 重启后，含原有未提交修改 | 807 passed / 2 skipped，105.73 秒 |
| 单独执行真实 Docker 沙箱集成测试 | 2 passed，17.87 秒；包含共享工作区、超时和输出超限后的进程清理 |
| 隔离 PostgreSQL 16 / Redis 7 验收 | 67 passed，72.78 秒；两个真实数据库连接的业务键竞争、并发 Outbox 发布、真实 Redis 接收后的确认丢失与重投/消费 ACK 均通过 |
| 数据库迁移 | SQLite 往返通过；真实 PostgreSQL 完整历史升级、0010 升降级往返、旧账本保留、未知结果和待投递记录的降级保护均通过 |
| 迁移图 | 唯一 head 为 `20261013_0010` |
| 静态补丁检查 | `git diff --check` 通过 |
| 独立整体审查 | 0 Critical、2 Important；两项均先复现，再修复并通过全量回归 |

Docker 重启后，两项 Docker engine 跳过已消除。剩余跳过项：Windows 无符号链接创建权限（1 项）；POSIX ownership 不适用（1 项）。默认回归使用 SQLite 和可观测 fake；未对运行中的业务数据库执行迁移。

PostgreSQL/Redis 验收通过 `tests/run_durable_services.py` 启动，仅使用本机已有镜像、随机名称和本机随机端口的临时容器。63 项现有行为断言切换到真实 PostgreSQL 独立 schema，另有 4 项迁移/并发/真实 Redis 用例；排除了内部自行创建 SQLite 的测试。运行结束已清理本次容器及匿名卷。迁移产生 6 条 Alembic `path_separator` 配置弃用提示，不影响通过结果。

复测命令（在项目根目录执行，使用已安装依赖的 Python 环境）：

```powershell
python -B -m pytest -o addopts='' -q -ra -p no:cacheprovider
python -B tests/run_durable_services.py
```

本次补验只增加测试入口和验证文档，无需修改业务实现。它验证了真实数据库连接并发和队列交互；尚未验证实际 Worker 进程强杀、Redis 主从故障切换、真实模型与外部业务提供方，以及完整 HTTP/WebSocket → Worker → 提供方的部署链路。

关键故障用例包括：模型决策提交后中断、工具结果提交后中断、只读调用中途退出并接管、成功终态重复恢复、累计轮次与时间预算、旧格式审批 checkpoint、响应丢失后只读查询补偿、跨任务业务 key 去重、参数/租户隔离、旧 Worker 延迟返回、成功/失败迟到结果恢复多个等待任务、Sandbox 未知结果、不完整事件/checkpoint 的整组回滚、审批 Outbox 回滚、Redis 投递失联与重复投递。

| 主要文件 | 作用 |
| --- | --- |
| `app/services/codeagent_agent_runtime.py`、`codeagent_execution_store.py` | 快照、恢复、执行阶段的原子事实 |
| `app/services/codeagent_tool_gateway.py`、`codeagent_side_effects.py` | 工具所有权、幂等凭证、未知结果与补偿 |
| `app/services/codeagent_dispatch_outbox.py` | 数据库投递意图、Redis 重试 |
| `app/services/persistence.py`、`codeagent_event_sink.py` | 状态/事件/审计事务与事件复用 |
| `app/api/routes/code_agent.py`、`app/workers/codeagent_worker.py` | API、审批与 Worker 恢复接入 |
| `app/db/models.py`、`app/db/session.py`、`alembic/versions/20261013_0010_durable_agent_execution.py` | 模型、兼容列、数据库迁移 |
| `tests/test_codeagent_durable_execution.py`、`test_codeagent_side_effects.py`、`test_codeagent_reconciliation_safety.py`、`test_codeagent_execution_atomicity.py`、`test_codeagent_dispatch_outbox.py`、`test_codeagent_durable_migration.py` | 新增行为与故障测试 |
| `tests/integration_durable_services.py`、`tests/run_durable_services.py` | 显式 PostgreSQL/Redis 验收及临时容器启动/清理；默认 pytest 不收集 |

隔离工作区保留实现提交 `3335ea3`、`c0b7893` 和审查修复 `c0b7967`。主目录以工作区改动交付，未替换现有分支或提交你原有的修改，未推送远程。

部署顺序、幂等 adapter 接入和当前限制见 [持久化执行与恢复](durable-agent-execution.md)。上线前执行 `python -m alembic upgrade head`，再启动新版 API/Worker。
