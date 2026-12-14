# 007 用户约束保全实施任务

需求见 [spec.md](spec.md)，代码落点与恢复顺序见 [plan.md](plan.md)。每项以对应断言和实测结果为完成依据，未执行项标为待验证。

| 任务 | 依赖 | 交付与完成条件 | 规格验收 |
|---|---|---|---|
| T01 建立二次压缩复现基线 | 无 | 早期硬约束经三次压缩与恢复后记录残缺/消失证据；断言模型实际收到的上下文。 | FR-01、FR-02 |
| T02 约束账本与来源校验 | 无 | 规则提取与整句保底、原文子串校验、稳定 ID、状态迁移、替代/撤销/冲突、伪造来源拒绝。 | FR-04 至 FR-07、FR-15 |
| T03 ContextBuilder 预算保全 | T02 | 硬约束优先预留、历史让位、超限明确失败、软约束省略可观测、渲染确定性。 | FR-01、FR-08 至 FR-10 |
| T04 Runtime 登记、恢复与继承 | T02、T03 | checkpoint 保存账本；恢复、子任务、旧快照重建、权限变化均不丢不串。 | FR-03、FR-13、FR-14 |
| T05 网关与 Verifier 执行 | T02、T04 | 路径/工具/只读等硬约束副作用前拦截；输出与验证类约束确定性复核；Verifier 约束集合与模型一致。 | FR-11、FR-12 |
| T06 本地 CLI 与全量回归 | T03 至 T05 | 本地共用构建器不回退；上下文、动态循环、恢复、网关、Verifier 回归通过。 | FR-16 及 FR-01 至 FR-15 |
| T07 长期记忆接口预留 | T03、T04 | 记忆配额与借用规则、checkpoint 记忆引用、约束冲突过滤、撤销不复活、reflect 不自动生成约束；记忆关闭时行为不变。 | FR-17 至 FR-22 |

## 开发与验证清单

- [x] **T01** 新增复现用例：约束位于长消息中部，含否定、数字、单位和例外；连续压缩三次并恢复，记录旧实现失败点。
- [x] **T02** 新增 `codeagent_constraints.py` 及账本测试；覆盖规则提取、整句保底、原文校验、重复登记、替代、撤销、冲突、助手/工具/附件伪造约束拒绝。
- [x] **T03** 修改 ContextBuilder；验证硬约束不被历史、摘要和记忆挤掉，超限返回 `constraint_budget_exceeded`，软约束省略有事件记录，渲染逐字确定。
- [x] **T04** Runtime 接入登记与 checkpoint；用专用 PostgreSQL 测试库验证中断恢复、子任务继承、旧快照重建、权限收紧和消息重放幂等。
- [x] **T05** 网关拦截可机器校验硬约束，Verifier 校验输出与验证要求；断言副作用零发生、事件含 constraint_id、Verifier 约束集合与模型一致。
- [x] **T06** 回归上下文构建、动态循环、持久化恢复、工具网关、Verifier 与本地 CLI；汇总 FR-01 至 FR-16 的执行环境、通过情况或待验证原因。
- [x] **T07** 接入记忆配额、借用与冲突过滤的预留接口；用替身 Provider 验证 FR-17 至 FR-22，记忆关闭时与 T06 基线一致。

## 完成口径

- T01 至 T06 完成才算约束保全第一版可验收；T07 只验收预留接口，不宣称长期记忆已实现。
- 规则提取的覆盖范围须在验收记录中单独说明；未覆盖表达不登记，不得误报为已保全。
- 涉及 PostgreSQL 恢复、Worker 中断和本地 CLI 的 FR 必须在对应环境实测，单元测试不能替代。

## 2026-12-14 验收记录

- 相关回归覆盖 23 个测试文件，523 通过，1 跳过。Windows 当前权限无法创建符号链接，跳过 `tests/test_codeagent_local_tools.py:46`。未运行整个仓库的所有测试。
- 最后调整复合撤销、授权问句及禁网命令后，另跑 007、上下文构建、工具网关、本地运行时与 CLI 专项，168 通过。两批用例有重叠，计数不累加。
- 首轮扩大回归时两条真实 MCP 用例失败。测试任务与 MCP 二次读取使用了不同的隔离 schema，已将 `real_mcp_runtime_context` 绑定到相同的测试引擎，保留原有断言。两条用例在专项和扩大回归中均通过。
- 在已配置独立本地 `VIBE_TEST_POSTGRES_URL` 的环境中运行下列命令可复验扩大回归。使用 pytest 的测试 schema，不指向业务库。

```powershell
python -m pytest -o addopts= -q -ra --tb=short tests/test_codeagent_constraint_runtime.py tests/test_codeagent_constraints.py tests/test_codeagent_constraint_enforcement.py `
  tests/test_codeagent_context_builder.py tests/test_codeagent_context_builder_runtime.py tests/test_codeagent_context.py `
  tests/test_codeagent_dynamic_loop.py tests/test_codeagent_durable_execution.py tests/test_codeagent_checkpoint_format.py `
  tests/test_codeagent_tool_gateway.py tests/test_codeagent_tool_gateway_invalid_inputs.py tests/test_codeagent_verifier.py `
  tests/test_codeagent_local_runtime.py tests/test_codeagent_local_cli.py tests/test_codeagent_local_tools.py `
  tests/test_codeagent_workspace_dedup.py tests/test_codeagent_model_protocol.py tests/test_codeagent_entity_memory.py `
  tests/test_codeagent_verifier_boundaries.py tests/test_codeagent_adaptive_budget.py tests/test_codeagent_context_trust.py `
  tests/test_codeagent_model_protocol_recovery.py tests/test_codeagent_gateway_context_escalation.py
```

| 场景 | 实际检查 | 主要测试，均在 tests/ 下 |
|---|---|---|
| FR-01、02、08 | 基线首次头尾摘录即丢失中间约束。回归从用户原文提取，依次按 6000、4800、4000 预算压缩并做 JSON 往返。逐次校验账本和渲染内容，保留“不要修改数据库迁移”和“最多 500 字，审计附录除外”。 | `test_codeagent_context_builder.py::test_constraints_survive_three_history_compressions_and_checkpoint_roundtrips` |
| FR-03、13、14、15 | 专用 PostgreSQL 保存 checkpoint，换 claim 恢复，子任务验证父快照。覆盖旧摘要伪指令、无来源、错误版本、跨会话、租户和权限标签变化。重放不改变状态。 | `test_codeagent_constraint_runtime.py`、`test_codeagent_constraints.py` |
| FR-04 至 07 | 验证替代链、临时覆盖与永久更正、选择性撤销、否定句和问句、引文采纳、同轮冲突。冲突时自动联网调用次数为零。 | `test_codeagent_constraints.py`、`test_preflight_blocks_even_automatic_web_tool` |
| FR-09、10 | 超限停止，软约束省略事件带 ID。在 model_decided 中断后恢复，Verifier 收到的 ID 与实际模型输入一致。 | `test_soft_omission_event_and_verifier_receive_exact_projection`、`test_hard_constraint_limit_matches_runtime_preflight_and_prevents_partial_rendering` |
| FR-11、12 | 缓存命中和已有审批请求仍受限。写 b.py 被拒，提供方未调用，拒绝记录含 ID。校验 JSON 纠正、长度、测试证据和追加收尾说明后的最终答复。 | `test_codeagent_constraint_enforcement.py`、`test_codeagent_constraint_runtime.py` |
| FR-16 | 本地 CLI main 入口在临时 Git 仓库读 30000 字符文件，第二轮仍携带原约束，越界文件不存在。另验收 JSON 答复与 stderr 报告分离。 | `test_local_constraint_survives_large_read_and_prevents_write`、`test_cli_diagnostics_never_break_json_output` |
| FR-17 至 22 | 替身 Provider 召回，检查配额、空结果借用、权限重验、建议与 reflect 过滤、撤销不复活、新记忆不能混入恢复批次。 | `test_codeagent_context_builder.py`、`test_memory_recall_stays_scoped_and_pinned_on_resume`、`test_recall_rechecks_permissions_and_never_revives_revoked_rules` |

另用两个独立 Python 进程执行 Worker 的 `_run_workflow_with_event_persistence`。第一进程在工具落库后、第二次推理前强制退出，测试驱动将 claim 换给另一进程。第二进程关闭开关后接管，核对模型输入及终态账本一致，数据库中成功工具调用和登记事件各一条。该实验使用真实 PostgreSQL 与脚本模型，未经过 Redis 投递或自动租约接管。

### 规则范围与限制

- 识别明确的只改路径、禁止改迁移、禁止联网或指定工具、只读、写前确认、日期范围、中英文、仅 JSON、字数、要求测试、顺序、假设与偏好。带明显约束词但无法归类的语句保留原文。引文只在相邻明确采纳时登记。中文或含空格的文件名请用反引号标注。
- 无标记转述、复杂条件、反问和自由文本例外没有通用语义解析。字数按 Python 字符数计算，保留例外原文，机器校验保守核对全文。语言校验采用字符特征。方法、假设及未分类原句由模型遵循，不能据此证明语义满足。
- 禁网时拒绝外部查询和无法确认网络隔离的测试、构建命令。时间窗涉及的日志、工单和 SQL 工具缺少可核验的结构化边界时拒绝调用。写前确认沿用服务端审批，本地无补丁审批令牌时拒绝。新增工具需要核对副作用和网络属性。
- 环境为 Windows、本地专用 PostgreSQL、脚本模型及临时工作树。未连接真实模型或长期记忆服务，未执行数据库迁移，未验证线上发布。
