# Readiness Gate 当前运行时证据修复设计

## 背景

`dynamic-agent-v1` 完成唯一运行时切换后，旧的 `codeagent_workflow.py`、`codeagent_plan_executor.py` 及其测试已被删除。`config/pilot_readiness_gate.json` 仍引用其中两个旧路径，导致 `plan_executor` 和 `deepresearch_retrieval` 两个必选检查被误判为阻断，`evaluate_readiness --gate` 返回 `blocked 49/75`。

根因是验收配置没有随运行时切换同步更新；当前 evaluator 的路径存在性检查和 required blocker 逻辑本身符合门禁契约。

## 目标

- 保留 readiness evaluator、最低分数、检查权重和检查 ID，避免破坏交付报告及责任人映射。
- 将旧 workflow 证据替换为当前动态运行时、Worker、Verifier、DeepResearch 和对应自动化测试。
- 增加回归测试，确保默认门禁不再引用已删除的固定工作流，并确保配置里的证据路径真实存在。
- 保留 RBAC 和模型治理的动态 warning；本次修复不通过降低标准制造假绿。

## 非目标

- 不更名 `plan_executor` 检查 ID。
- 不调整权重、最低分数、required 属性或动态评分规则。
- 不修改 Agent Runtime、Worker、DeepResearch、RBAC 或模型网关行为。
- 不处理真实任务回答中关于 `/api/v1` 路由前缀的错误推断。

## 设计

### 门禁证据

`plan_executor` 保留兼容 ID，但标题更新为当前动态 Agent 任务链路。它的证据指向：

- `app/services/codeagent_agent_runtime.py`
- `app/workers/codeagent_worker.py`
- `app/services/codeagent_verifier.py`
- `tests/test_codeagent_agent_runtime.py`
- `tests/test_codeagent_task_events.py`

`deepresearch_retrieval` 保留现有源码与文档证据，并把旧 workflow 测试替换为直接覆盖检索能力及 MCP 接入边界的测试：

- `app/services/deepresearch_retrieval.py`
- `app/services/codeagent_mcp_tools.py`
- `docs/codeagent-rag-retrieval.md`
- `tests/test_codeagent_external_rag.py`
- `tests/test_codeagent_mcp_service.py`

### 回归保护

新增独立的 commercial readiness 配置契约测试，直接加载默认门禁并验证：

1. 所有必选检查的证据路径在仓库中存在。
2. 默认门禁不再包含 `codeagent_workflow.py`、`codeagent_plan_executor.py` 或对应已删除测试。
3. 现有 evaluator 测试继续验证 RBAC 和模型治理动态状态，不改变其语义。

测试必须先在旧配置上因陈旧路径失败，再修改配置使其通过。

### 运行与错误行为

evaluator 保持不变：未来任何配置证据被删除时，必选检查仍会进入 `blocked`，CLI 的 `--gate` 仍返回非零退出码。修复后当前仓库的必选证据齐全，默认环境中的 RBAC、模型治理 warning 继续参与计分，但不会伪装成 required blocker。

## 验收标准

- 新增配置契约测试完成红绿循环。
- `python -m app.cli.evaluate_readiness --gate --pretty` 返回零退出码且状态为 `pilot_ready`。
- readiness、RBAC、模型治理、运行时切换相关测试通过。
- 完整 Python 测试套件通过。
- `git diff --check` 通过，且修改范围仅包含设计文档、readiness 配置和对应测试。
