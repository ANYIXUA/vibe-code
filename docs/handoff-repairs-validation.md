# Agent Backend 文档审查修复与验收

日期：2026-10-15。对应 `docs/superpowers/plans/2026-10-14-handoff-repairs.md`，在既有未提交工作树上增量修复。本文只说明本次实际代码与验证，不把参考文档的设计等同于项目现状。

## 修复结果

| 问题 | 当前行为 | 主要文件 |
| --- | --- | --- |
| 一次失败截断任务回放 | Worker 区分 attempt_failed 与任务失败；WebSocket 持续读到空页，再根据 Task 当前状态结束；恢复终态和等待审批任务也补齐历史 | `app/workers/codeagent_worker.py`、`app/api/routes/code_agent.py`、`frontend/console/src/websocketTaskStream.js`、`App.jsx` |
| 第二次审批被第一次历史审批截断 | 服务端排空历史后发 stream_paused；前端收到它才展示审批操作，避免使用旧 token | 同上；`tests/test_codeagent_retry_replay.py`、前端 controller 测试 |
| 治理开关被当作治理能力 | HTTP 前脱敏、检查长度与原子预占；每次调用保存 usage/价格/耗时/错误；熔断和自动降级如实报告未实现 | `app/services/model_gateway.py`、`model_governance.py`、`app/db/model_call.py` |
| 模型错误统一重试且丢失类型 | 参数/鉴权错误不重试，临时错误在 Gateway 有限重试，Runtime 保留 typed error，Worker 不叠加重试预算 | `app/services/model_errors.py`、`codeagent_agent_runtime.py`、Worker |
| 恢复绕过重试上限 | 超时恢复与正常失败共用重试上限；最终失败和 DLQ 投递意图同事务，Redis 恢复后补投 | Worker、`app/services/codeagent_dispatch_outbox.py` |
| 取消、租约和状态边界不完整 | 中央状态边约束；取消意图与安全点；claim 绑定的独立心跳和显式租约；过期执行者不能提交进度 | `app/services/persistence.py`、Runtime、Worker、Tool Gateway |
| 查询得到确定失败却不能修复 | 可信适配器明确标记 definite_failure 时原子修复 receipt/关联调用/事件；普通 failed 仍是未知 | `app/services/codeagent_side_effects.py` |
| 运维语义不清 | DLQ replay 只重投消息；业务重跑创建新 Task；清理只处理终态已投递记录和所有 Redis 消费组安全水位前的已确认消息 | `app/cli/replay_dlq.py`、`prune_codeagent_transport.py`、`docs/runbook.md` |

取消不能撤销已发生的操作，未知副作用也不能因为“可重试”而自动重发。数据库事实和可信提供方查询结果决定恢复行为。

## 验证方式

本次修复期间的验证记录如下。下文“启动恢复补充”记录 Docker 恢复后新增的启动与命名冲突修复；旧的环境阻塞记录保留为历史。

| 检查 | 结果 | 证据 |
| --- | --- | --- |
| 完整 Python 回归（含启动恢复、收尾与协议修复） | 887 passed / 2 skipped / 0 failed，113.03 秒 | `max-turns-markup-full.log` |
| 租约、状态、错误与回放定向回归 | 70 passed，14.13 秒 | `control-lease-green.log` |
| 模型发送边界定向回归 | 37 passed，25.41 秒 | `model-deadline-green.log` |
| 前端测试 | 23 passed / 0 failed | `frontend-final.log` |
| 前端生产构建 | exit 0 | `frontend-build-final.log` |
| PostgreSQL/Redis 收尾持久化复验 | 115 passed / 0 skipped / 0 failed，153.09 秒；之后文本协议包装改动由完整回归覆盖 | `max-turns-services.log` |
| 真实 Docker Sandbox 补测 | 2 passed，19.39 秒；也在完整回归中通过 | `docker-restored.log` |

最终完整回归只剩 2 项平台跳过，分别需要 Windows 符号链接权限和 POSIX ownership。上一轮 Docker 环境跳过已补测关闭。PostgreSQL/Redis 115 项通过，包含租约、预占后 deadline、带外键的其他模块模型表共存以及最终轮限制的恢复；临时容器与卷已由 runner 清理。6 条 Alembic 配置弃用提示不影响结果。

已尝试启动 Docker Desktop；引擎管道 `dockerDesktopLinuxEngine` 未建立。2026-10-15 启动日志显示 backend 初始化写配置失败：`createtemp <HOME>\AppData\Roaming\Docker\settings-store.json.tmp-*: file already exists`。只读检查未发现匹配的临时配置文件，不能据此判断有残留文件可删。需要先恢复 Docker，再重跑服务 runner 和 Sandbox 测试。没有重置 Docker 数据、改写它的配置或迁移业务数据库。

默认测试使用隔离 SQLite，模型 HTTP 由替身响应，无真实模型或业务提供方调用。PostgreSQL runner 设计为创建随机名称、带专属 label 的临时 PostgreSQL 16/Redis 7 服务，只清理自己创建的容器与卷，不使用项目 `.env` 或业务库。

```powershell
Set-Location D:\AgentAIProgect\vibe-code
python -B -m pytest -o addopts= -q -ra
python -B tests/run_durable_services.py
python -B -m pytest -o addopts= -q -ra tests/test_codeagent_sandbox_docker_integration.py
Set-Location frontend\console
npm.cmd test
npm.cmd run build
```

定向复测：

```powershell
python -B -m pytest -q tests/test_codeagent_retry_replay.py tests/test_codeagent_websocket.py
python -B -m pytest -q tests/test_model_boundary_accounting.py tests/test_codeagent_model_error_contract.py
python -B -m pytest -q tests/test_codeagent_task_controls.py tests/test_codeagent_reconciliation_safety.py
python -B -m pytest -q tests/test_codeagent_handoff_migration.py tests/test_codeagent_retention.py tests/test_compose_config.py
```

上述日志位于本地忽略目录 `.superpowers/sdd/2026-10-14-handoff-repairs/`，还包括修复前 RED、定向 GREEN 和隔离迁移结果。CI 增加独立 PostgreSQL/Redis 验收 job，并作为镜像构建的前置条件；尚未推送或执行远端 CI。

## 启动恢复补充（2026-10-15）

用户按启动步骤运行后，Docker 已恢复；控制台连接拒绝的直接原因是 API 迁移退出。Worker 启动无条件调用 ORM create_all，提前创建了 receipt/dispatch 新表，但未升级旧表或 Alembic 版本，导致 API 从 0009 升级时重复建表。另有其他模块持有 public.model_calls 并被 usage_records 外键引用，与新模型账本名称冲突。

- Worker 和 create_user CLI 仅在开发 SQLite 环境自动初始化结构；PostgreSQL 由 Alembic 管理。
- Compose 添加 API 健康检查，Worker 等待 API 健康后才启动，保证自动迁移先完成。
- 本项目模型账本使用 `codeagent_model_calls`、`codeagent_model_quota_buckets`；保留其他模块的 `model_calls`、`usage_records` 与外键。
- 修复前用 pg_dump 创建备份：`D:/Temp/codeagent-before-startup-repair-20261015.dump`，已验证归档可读。首次清理事务遇到外键即自动回滚，没有修改数据；随后仅移除两张锁定并确认为空的本项目 receipt/dispatch 表，交由正常迁移重建。
- 已正常迁移到 `20261014_0011` 并重建、启动本机 API/Worker；API healthy，18001 端口监听，`/api/v1/health` 和 `/api/v1/ready` 均返回 200。
- 原有 51 个任务、48 条工具调用、576 条事件的数量保持一致；数据库中的其他模块模型表及引用均保留。
- 新增回归：PostgreSQL Worker/CLI 不发建表 DDL、SQLite 开发初始化仍可用、标准及开发 Compose 的启动顺序、迁移与已有模型表/外键共存。启动定向 43 passed，模型及命名隔离定向 35 passed。
- 浏览器工具未取得当前标签页访问权限，未进行页面内容核验；需用户刷新控制台确认界面显示。

恢复运行命令（当前库已完成迁移）：

```powershell
Set-Location D:\AgentAIProgect\vibe-code
docker compose up -d --build api worker
docker compose ps
```

控制台：`http://localhost:18001/console/`。日志：`docker compose logs --tail 100 api worker`。

## max_turns 收敛修复（2026-10-15）

失败任务 `4a7ba805-433f-4e35-b69e-3c85e0f269f8` 的 8 次模型决策全为 call_tool：文档、符号、源码、422 释义查询之后继续读取源码，直到第 8 次工具返回后直接耗尽预算。工具均成功，重试次数为 0；这次不是工具超时或数据库故障。

修复保持默认 8 轮总预算，每轮明确提示轮数，最后一轮不提供新工具，用于总结已有证据与不足。未提供工具的模型请求省略空 tools/tool_choice 字段；若模型仍返回工具请求，Runtime 在执行前拒绝。最终答复继续通过原验证器。限制随决策持久化，崩溃恢复也不能补执行被禁止的末轮工具；旧 checkpoint 的既有工具决策保持原契约。

- RED：3 项新增收敛/边界回归失败，未验证测试声明的拒绝检查原本即通过。
- GREEN：相关执行/取消/原子性回归 91 passed；完整回归 884 passed / 2 平台跳过，129.08 秒；隔离 PostgreSQL/Redis 115 passed，153.09 秒（含末轮恢复与旧 checkpoint 两项新回归）。
- 后续只补强了模型提示：跟随用户语言、引用已观察的源码位置、按 path/decorator/request schema 定位路由；缺少实际请求体和 validation detail 时披露不足，不把通用 HTTP 解释写成已确认的具体原因。补强后定向 61 passed。
- 已重建并启动本机 API/Worker。新的真实模型只读子任务保留 parent_task_id，原失败记录保持终态；真实报告检查单独记录在本节后续验收，不以状态 completed 等同于事实完全正确。

第一份真实试验子任务 `2bece79c-0e6e-4ff7-b03e-0efd5e236204` 在 5 次模型调用、4 次成功只读工具调用后完成，证明循环能提前收敛；但报告含未读取路由文件的位置推断，因此没有把它作为准确的 422 根因验收。它暴露了提示与语义判定的质量边界。最终证据提示复验使用新子任务 `501a1085-5a56-433c-b806-f510a9494893`，不修改前两次历史。

后续真实验证发现，`501a1085` 的 completed 正文实际是带 `</tool_call>` 的工具调用文本，不能算有效最终答复。已补充原生文本解析拒绝规则，禁止把这类控制标记当作普通答案，也不会转而执行它。最终轮把已有工具历史引用为 `untrusted_execution_history` 数据，不再给兼容提供方原生 tool-call 消息历史；同样遵守上下文预算、权限和完成验证器。

这两处协议问题的 RED 为 3 项失败，GREEN 相关测试 93 passed，随后完整回归 887 passed / 2 平台跳过。子任务 `c0f79baf` 在第 7 轮 log_query 被权限策略拒绝，保持失败；没有通过扩大日志权限来获得成功。

最终真实限定试验 `0ff6d41a-68ae-4194-a913-f52bbd0135a1` 明确增加“仅读源码/文档、不访问日志/工单/数据库、缺少请求与detail就披露不足”的范围。它在 8 次模型调用、7 次成功工具调用后，第 8 轮 finalization_only=true 生成 1549 字中文正文并通过验证。真实认证 WebSocket 回放从0完整返回44条连续事件，含 verification_passed/answer_generated/completed，stream_end 的 last_sequence=44、task_status=completed；回放不调用模型或工具。模型与数据库事实来自本机部署，不等同于浏览器视觉验收。

该报告明确尚未观察到真实请求体/422 detail，并引用了本地演示日志。演示日志不能证明用户生产请求缺少 query；报告中的具体排障假设仍需原始请求、真实错误和源码复核。确定性验证器与提示约束不能证明每一条自然语言结论都正确，本轮验收结论限定为执行收敛、协议终态和真实事件一致性。原失败任务及全部试验记录均保持原终态；重试业务问题需创建新任务。

## 后续部署与人工验收

新增迁移 head 为 `20261014_0011`，已应用于本机项目库。其他环境按现有部署流程停止接收新任务并处理在途任务、备份数据库，更新 API/Worker 镜像，再执行：

```powershell
docker compose run --rm api alembic upgrade head
docker compose up -d api worker
docker compose exec api alembic current
```

该命令以使用仓库 Compose 为前提；自定义部署使用对应的发布命令。仅重启 Docker 不会自动应用代码、重建镜像或升级数据库。迁移降级遇到取消/租约/模型账本事实会拒绝丢弃数据。

启用月度费用上限前，配置全部使用模型的 `MODEL_PRICE_CATALOG`（provider/model、input_per_million、output_per_million、currency、version）和一致的 `MODEL_BUDGET_CURRENCY`。价格必须由部署方核实，测试价格不可用于真实计费。账本默认始终启用，缺表或数据库不可用时拒绝发送模型请求。`MODEL_MAX_OUTPUT_TOKENS` 默认 1024。

建议在隔离验收环境检查以下业务行为：

1. 注入一次临时故障再成功，从 0 与中途游标回放；最终 UI、Task 状态和末尾 sequence 一致。
2. 同一任务两次触发审批，刷新后只显示最新审批；完成任务超过一页事件时能回放全部历史。
3. 对自己的运行任务调用 `POST /api/v1/code-agent/tasks/{task_id}/cancel`，确认先记录取消意图，安全点后 cancelled；其他租户无法操作。
4. 令 Worker 中断、租约过期，检查恢复复用 checkpoint 且消耗重试预算；旧 Worker 的晚到失败和进度不能改写任务。
5. 查看 codeagent_model_calls 与 codeagent_model_quota_buckets，核对合成脱敏、失败调用、额度耗尽零请求及未知用量保守预占。
6. 未知副作用保持人工核对；只有可信 lookup 明确确定失败才修复，不增加发送次数。

## 当前限制

- 熔断、备用模型自动降级仍未实现，治理报告不会宣称 ready_for_pilot。
- urllib 的 socket 超时不是整个响应的硬性墙钟中断；发送/重试前检查 deadline，Runtime 返回后再检查总耗时。持续缓慢响应仍需后续改进。
- 没有真实模型价格或 usage 时不猜测费用；未知用量保留预占，进程崩溃后的预占需要账单核对。
- 模式脱敏不能保证识别任意自由文本秘密；调用账本的 succeeded 表示 HTTP 响应成功，语义决策错误由 Runtime 事件说明。
- 未实现人工覆盖未知副作用的通用 API；没有可靠 lookup 时继续人工核查。终态重跑通过 fork 新任务完成。
- 事件、checkpoint、审计、模型账本、receipt 和 DLQ 的长期归档尚需组织保留策略，本次清理命令不删除这些事实。
- 本机 Compose 已恢复运行；这不等于完整生产链路验收，测试使用模型/业务提供方替身，未进行浏览器人工交互验收。

既有用户配置变更保留；`opencode.json`、Dockerfile、README 等已与本轮起点做哈希核对。代码未提交、未推送。

## 2026-10-15 自适应轮数与单任务预算验收

按用户确认实施有界自适应预算：软阈值8轮，最近4轮取得新证据时延长4轮，硬上限24轮（含答复），连续3个工具结果没有新增证据则提前收尾。单任务 Token 配额默认250000，覆盖提供方重试及 MCP 内部模型调用；金额限额已实现但默认关闭，启用需要核实价格。原60秒总时限和20秒模型时限保留；它们仍不能强制中断整个慢速 urllib 响应。配置、恢复语义和测试入口见 [Agent Loop 自适应预算](agent-loop-budget.md)。

本轮新增证据：

- 最终完整 Python 回归：**913 passed / 2 skipped / 0 failed，133.92s**；日志 `.superpowers/sdd/2026-10-14-handoff-repairs/adaptive-acceptance-full.log`。
- 最终隔离 PostgreSQL/Redis：**130 passed / 0 failed，172.10s**，6条现有 Alembic 配置弃用警告；临时容器及匿名卷由带唯一标识的 runner 清理。日志 `adaptive-acceptance-services.log`。
- 独立审查复现“一个工具结果后反复提交验证失败答案，旧证据持续买轮数”的问题。RED为24次模型调用，修复按实际证据取得轮次判断后于第8轮停止；审查者独立复测10项通过，无其他阻断问题。
- 决策、收尾原因和预算策略通过持久化恢复测试；首次模型调用前初始化 checkpoint、网关更严格额度、未知历史费用、并发准入、usage结算、MCP上下文边界均有针对性覆盖。初始化阶段新增后，审批测试断言明确的三个phase，原子性测试确认模型决策写入失败仅保留初始化策略，不保留工具意图、决策或审计事实。
- 本机 API/Worker 已构建并更新；更新前活动任务数为0。容器内实际配置均为24/8/4/3/250000；健康和就绪HTTP200，API healthy、Worker running。真实 MCP stdio 在预算上下文下执行本地只读 error_code_query，成功且未公开内部元数据。日志 `adaptive-deployed-smoke.log`；未创建业务任务或发送付费模型请求。

本轮不修改 `.env` 或用户的 `opencode.json`（SHA256与任务起点一致），不需要新迁移，不重开旧终态任务。前端未修改，本轮未重复前端构建或浏览器交互验收。已有控制台刷新后创建新任务即可使用新预算。这里记录实施验收时的工作区状态；后续提交、合并和推送以 Git 历史及远端校验为准。

合并前复验：后端913通过/2跳过，控制台23通过且构建成功，配置安全测试40通过。测试中的历史弱密码明文已移除，以占位输入及摘要保留校验，不改变本机账号。选定提交文件已比对本机敏感配置并检查令牌/私钥模式；未发现匹配。附件、面试资料和学习笔记等无关未跟踪文件保留本地，不随本轮提交。
