# F05 工具复查实施任务

需求见 [spec.md](spec.md)，代码落点、恢复顺序和回退方式见 [plan.md](plan.md)。每项以对应断言和实测结果为完成依据。

| 任务 | 依赖 | 交付与完成条件 | 规格验收 |
| --- | --- | --- | --- |
| T01 建立回归基线 | 无 | 通过动态 Runtime 复现同参复查被旧规则拦截。断言网关进入次数、持久化调用 ID 和发送次数。 | FR-01、FR-02、FR-13 |
| T02 共享虚拟路径规则 | 无 | 验证相对与绝对路径指向同一文件版本。覆盖目录范围、路径模式、不同挂载点及非法路径。 | FR-07、FR-14、FR-15 |
| T03 接入正常执行路径 | T01、T02 | 文件级和工作区级按各自版本判断。可信的有效补丁只计一次。重复 ID、同参重写、网关审批与预算遵循既有规则。 | FR-01 至 FR-07、FR-11、FR-13 至 FR-15 |
| T04 接入检查点恢复 | T03 | 在三个提交边界中断并恢复，对照调用身份、判定、审批及发送次数。覆盖旧快照、结果回放和未知写入。 | FR-08 至 FR-10、FR-12 至 FR-14 |
| T05 复核与验收 | T04 | 先由 reviewer 审查路径、信任边界及恢复语义，再由 verifier 对照 FR 核查最终版本和测试证据。 | FR-01 至 FR-15 |

## 开发与验证清单

- [x] **T01** 新增 `tests/test_codeagent_workspace_dedup.py`。先运行目标文件变更后的同参复查，记录旧实现的失败，再加无变更、同参拦截和无关文件变更对照。测试文件由测试代理负责，可与 T02 并行。
- [x] **T02** 修改 `codeagent_sandbox_paths.py` 及其路径测试。用 `python -m pytest -q tests/test_codeagent_sandbox_paths.py tests/test_codeagent_workspace_security.py` 验证路径规则和既有沙箱边界。路径实现与测试由同一代理负责。
- [x] **T03** 主控修改 `codeagent_agent_runtime.py`。验证相同目标补丁、两次补丁恢复原内容、无关文件变更、无效补丁、目录差异和参数变化。确认异常或用途无关的工具仍按原规则收尾。用 `python -m pytest -q tests/test_codeagent_workspace_dedup.py tests/test_codeagent_dynamic_loop.py` 验证。
- [x] **T04** 主控在同一 Runtime 文件接入恢复。使用专用 PostgreSQL 测试库运行新增恢复用例及 `tests/test_codeagent_durable_execution.py`、`tests/test_codeagent_model_protocol.py`、`tests/test_codeagent_model_protocol_recovery.py`、`tests/test_codeagent_confirmation_api.py`。记录每个中断点的派发次数和账本 ID，以及新旧审批是否关联本次调用。
- [x] **T05** 回归 `tests/test_codeagent_tool_gateway.py`、`tests/test_codeagent_tool_gateway_invalid_inputs.py`、`tests/test_codeagent_sandbox_tools.py`、`tests/test_codeagent_verifier.py` 和 `tests/test_codeagent_local_runtime.py`。用真实沙箱验证临时工作区，同时确认旧快照可读取及回退后的原版判定。汇总各 FR 的执行环境、通过情况或待验证原因。

## 验收记录

2026-12-13，Windows，Python 3.14，临时 PostgreSQL 19 实例和独立测试 Schema。T01 在旧 Runtime 上复现了第三次请求被拦截，读、写实际各派发一次。新实现的 `tests/test_codeagent_workspace_dedup.py` 共 33 项通过。模型由脚本驱动，普通工具返回由替身提供。下表列出的补充实验在临时目录执行。

| 场景 | 实测结果 |
| --- | --- |
| FR-01、FR-02、FR-03 | 读取、指定文件差异、全量差异两种参数、测试、构建共六种输入。补充 18 项对照全部通过，依次覆盖无修改重复、补丁后连续复查、两次修改恢复原内容。各组实际派发检查的次数分别为 1、2、3。 |
| FR-04、FR-05、FR-06 | 空变更、路径矛盾、无效摘要与相同内容均保留旧版本。重复模型 ID、重复写操作和无关查询均被拦截。既有本地 CLI 测试通过。 |
| FR-07 | 检查规范 JSON 键顺序及不同 trace_id。网关拒绝读取参数中额外的 timestamp，零发送、零账本行。 |
| FR-08、FR-13、FR-14 | 在提交补丁、持久化复查提案、提交复查结果后三处恢复。每组原读取与复查共两条不同调用 ID，补丁一次。改 b.py 后，同参读取 a.py 和单文件差异各累计执行两次，工作区级检查各三次。真实本地沙箱中重启后读到新文件内容。另以独立 Python 子进程和新数据库连接接管，合法重读一次，下一次同参请求被拦。 |
| FR-09 | 复测重新请求审批。补充 FastAPI TestClient 进程内 HTTP 测试，以测试身份和队列替身运行真实确认路由，旧令牌返回 403，新令牌首次 200、复用 409。拒绝复测及审批前取消均无新增发送。 |
| FR-10 | 同一写回执由两个调用 ID 引用，提供方收到一次写入，文件与工作区版本各推进一次。原有未知结果及接管用例覆盖禁止重发。 |
| FR-11、FR-12 | 既有 Verifier、预算、重复收尾及快照校验回归。缺摘要或缺回执键的记录保持原版本。补充回退实验证明旧 Runtime 可读取新检查点并按旧规则拦截同参请求。 |
| FR-15 | 目录范围区分 src 与 src2，路径模式按工作区判定。临时 Git 工作区使用真实本地沙箱执行目录差异检查，写入前结果为空，写入后仅包含被修改的文件。 |

### 回归范围与遗留问题

执行 T02 至 T05 列出的测试文件，另含 `tests/test_codeagent_side_effects.py`。最终结果为 337 通过、5 跳过、3 失败，包含 33 项 F05 专项。5 项跳过涉及 Windows 符号链接、目录联接及 POSIX 文件归属。临时实验单独计数。

将本次涉及的两个业务模块换成 `724e8ee4` 中的代码，在同一工作区和隔离数据库环境重跑下列三项，失败与当前版本一致。

- `test_dynamic_loop_real_mcp_invalid_range_terminates_immediately` 和 `test_dynamic_loop_real_mcp_missing_path_remains_recoverable` 均耗尽脚本模型响应。PostgreSQL 日志显示 MCP 查询所在测试 Schema 缺少 `codeagent_tasks`。
- `test_server_adapter_receives_business_key_outside_database_transaction` 期望成功，实际进入 `manual_review`。该用例直接调用网关。

复核后收紧了缺少原始回执关联时的计数条件。独立验收检查了文件版本、证据和恢复规则。生产模型、外部 MCP 服务、真实队列调度以及跨任务共享写入均超出此次实测范围。
