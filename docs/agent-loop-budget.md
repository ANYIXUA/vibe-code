# Agent Loop 自适应预算

本次调整保留现有 Run API、Worker、ToolPolicyGateway、验证器和 checkpoint 链路。目标是让复杂任务在取得新证据时继续，同时限制重复探索及模型消耗。

| 配置 | 默认值 | 行为 |
| --- | ---: | --- |
| `CODEAGENT_AGENT_SOFT_TURNS` | 8 | 首次检查是否值得继续的轮次，包含答复 |
| `CODEAGENT_AGENT_TURN_EXTENSION` | 4 | 最近四轮内取得新证据时延长四轮 |
| `CODEAGENT_MAX_AGENT_TURNS` | 24 | 模型决策硬上限，最后一轮只生成答复 |
| `CODEAGENT_AGENT_NO_PROGRESS_TURNS` | 3 | 连续三个已完成工具轮次没有新增证据时进入收尾，同轮多条观察只计一次 |
| `MODEL_TASK_TOKEN_BUDGET` | 250000 | 单任务模型 Token 发送前预占上限 |
| `MODEL_TASK_COST_BUDGET` | 0 | 金额上限；默认关闭，正数需要真实价格配置 |

这些初始值可调整，不代表所有任务的最优参数。已有环境变量会覆盖默认值；把硬上限设为 0 或无限值会被配置校验拒绝。

工具返回的源码行、命中项等结构化内容用于去重。证据由本地 `MCPToolDefinition.evidence_contract` 声明，内置绑定位于 `app/services/codeagent_evidence.py`。每个契约声明版本、精确路径、业务字段投影、必需字段和字段类型，以及文件路径或 SQL 列名等上下文；不会递归删除叫 `status`、`score` 的业务字段，也不会自动解包未知结构。

查询词、摘要、检索评分和截断引用不会单独成为新证据；日志的真实时间戳、SQL 行里的业务评分则按各自契约保留。重叠源码只计算新增行。未知工具、未声明契约、结构不匹配、非 JSON、非有限数字，以及超过深度 32、节点 20000 或证据字节边界的数据都不授予进展。工具改名时必须显式绑定原契约；新增返回结构须同步更新契约及版本和测试。契约不进入公开工具目录，模型或工具结果自报的指纹不受信任。

执行中每条追加观察仅提取一次；进展缓存仅在当前执行内存中存在，恢复时从账本核验过的观察重建。旧观察缺少 `turn` 时只按唯一 `model_tool_call_id` 关联决策，无法关联时保守忽略并记录原因，不再按位置猜测轮次。审批等待及执行中观察不计为完成轮次；验证器反馈轮不计停滞，但仍消耗软/硬轮数。验证器反复拒绝同一答案时，旧证据不会持续延长预算。结构化证据新颖度不证明相关性或任务完成；权限拒绝、完全重复调用、副作用与人工审批继续遵守既有规则。

`codeagent_evidence_extractions_total{tool_name,reason}` 记录提取结果，包含 `evidence`、`empty`、`not_succeeded`、`unknown_contract`、`invalid_shape`、`invalid_payload`、`missing_turn`。未知名称统一使用 `__unknown__`，避免无界标签；异常原因写 warning 日志，正常空证据写 debug 日志，不记录结果正文。指标统计提取次数，恢复重建会再次计数。配置、模型边界和检查点校验共享 `app/core/codeagent_limits.py` 的执行上限，恢复轮数和消息容量由轮数上限派生。

例如新增返回 `{"data": {"documents": [{"id": "a", "body": "source"}]}}` 的工具，可以在它的 `MCPToolDefinition` 中绑定：

```python
evidence_contract=EvidenceContract('documents-v1', (
    EvidenceSelector(
        ('data', 'documents'),
        fields=('id', 'body'),
        required=('id', 'body'),
        field_types=(('id', 'string'), ('body', 'string')),
    ),
))
```

选择器只处理声明的路径和字段；返回结构迁移时应同步修改声明及版本，不能依赖未知字段自动成为证据。完整业务字典可用 `fields=None` 显式声明，例如 SQL 行；这种声明仍受 JSON 与资源边界校验。

收尾时不再向模型提供新工具，要求说明已观察到的事实、未确认项和后续动作，再经过原有验证器。无进展收尾会附加证据不足说明；验证失败仍为失败，不会为了返回 completed 放宽证据要求。最终事件 `result.loop_budget` 含 `turn_limit`、`hard_turns`、`no_progress_count`、`evidence_count`、`last_progress_turn`、`finalization_reason`，可区分硬上限、软阈值和无进展收尾。

预算策略在首次模型调用前保存。模型决策中的收尾限制和原因随 checkpoint 持久化；恢复时预算只能收紧，已保存的收尾决定不能转为新的工具执行。旧 checkpoint 的待执行工具决策仍保留原有契约。已完成或失败的旧任务不会自动续跑；重新执行使用已有 fork/新建任务入口。

每次推理的上下文上限随 checkpoint 保存。恢复任务时读取该任务上次保存的上限。续聊时读取当前分支最近一个记录了上限的前序任务，并与当前配置取较小值。旧记录缺少该字段且分支上没有保存的上限时，使用当前配置。历史问答能放下时保留全文。空间不足时保留各轮问答的首尾摘录，再按从旧到新的顺序省略放不下的记录。完整历史仍由原任务保存。系统指令和当前问题必须完整放入预算。

模型额度使用已有 `codeagent_model_calls` 和 `codeagent_model_quota_buckets`，无需新增数据库迁移。每次 HTTP 请求（包括重试）先保守预占，返回可靠 usage 后结算，未知用量保留预占。账本涵盖升级前已有调用，重新创建 Gateway 或 Worker 不会清空消耗。任务桶加锁后再准入，并与部署级日/月配额同时生效。MCP 内部模型调用通过私有 stdio 元数据关联到同一任务；元数据不进入模型工具 schema、业务参数或公开结果，也不授予工具权限。

金额上限使用 `MODEL_BUDGET_CURRENCY` 和 `MODEL_PRICE_CATALOG` 的已核实价格快照。没有价格、历史费用未知或币种不一致时会拒绝请求，不猜测费用。网关自身、任务 checkpoint 和继承上下文的限额取更严格值。若剩余额度不足以再生成答复，任务保留证据并明确失败；不能承诺永远还有生成最终答复的额度。

现有总时限和单次模型时限仍保留，默认分别为 60 秒和 20 秒。urllib socket 超时仍不能强制中断整个持续缓慢的响应，因此这次不能声称已经实现严格墙钟中断。提供方如果不遵守输出上限，系统记录实际用量并拒绝后续请求，无法撤销已发生的消耗。详见 [模型治理策略](model-governance.md)。

## 验证

在仓库目录执行针对性测试：

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) '.venv/Lib/site-packages'
& 'D:\anaconda3\envs\dev\python.exe' -B -m pytest -o addopts= -q -p no:cacheprovider tests/test_codeagent_evidence_contract.py tests/test_codeagent_adaptive_budget.py tests/test_codeagent_durable_execution.py tests/test_model_boundary_accounting.py tests/test_codeagent_mcp_cancellation.py
```

用例还包括 `tests/test_codeagent_evidence_contract.py` 中的契约误判与增量回归。用例覆盖：有新证据延长至硬上限、空查询/重复命中提前收尾、旧证据不能支持验证器反馈循环、收尾轮拒绝工具、首次请求前保存策略、恢复不重置预算、并发准入、usage 结算、未知费用拒绝及 MCP 上下文传递。模型/工具提供方采用可控替身，不产生真实模型费用。

真实 PostgreSQL/Redis 验收使用临时、独立容器和随机 schema：

```powershell
& 'D:\anaconda3\envs\dev\python.exe' -B tests/run_durable_services.py
```

更新本地服务：

```powershell
docker compose up -d --build api worker
```

刷新控制台并创建新任务。在事件中核对轮次和 `loop_budget`，同时检查最终答复披露的证据缺口；不能仅凭 completed 判断具体问题已经解决。
