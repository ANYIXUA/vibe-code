# CodeAgent 上下文信任状态与跨工具预算设计

日期：2026-08-11

## 目标

在现有 ToolPolicyGateway（单次调用级、静态 risk allow/ask/deny）之上增加两条确定性防线，不改动 Agent Runtime 核心决策协议：

1. **上下文信任状态**：追踪"敏感/不可信数据是否已进入会话"，在敏感状态下自动收紧外发/写入类工具。对抗 Lethal Trifecta（私有数据 + 不可信内容 + 外发能力三者齐备时的 prompt injection），参考 archestra 的 Tool Call / Tool Result 双层策略。
2. **跨工具预算**：按任务聚合工具执行消耗（沙箱执行次数、累计耗时、写入次数、T3 调用上限），超预算时 deny 或转入 `waiting_confirmation`，参考 helio 的 budgets 资金池模型。

两条防线均以 `codeagent_tool_calls`（Ledger）为唯一事实来源，复用现有幂等、checkpoint、outbox 机制，不新增旁路。

## 范围

本次包含：

- 工具结果信任分类器（`trusted_data_policies`）与策略加载、fail-closed 校验。
- 会话信任状态重算（每轮从 Ledger 计算，不持久化状态，保留首个污染边界）。
- Gateway 决策输入增加 `context_is_trusted` 维度；`allow` 在敏感状态下对"外发/写入类"工具升级为 `ask`/`deny`，拒绝理由指名污染源 tool_call。
- 预算桶定义（`budget_policies`）、按任务聚合扣减、超额 `deny`/`require_approval`。
- 迁移 `20260811_0009`：`codeagent_tool_calls.result_trust` 列 + 预算记录表 + 索引。
- Console/事件流展示：敏感边界提示、预算用量与超额审批卡片。
- Golden 场景与单测覆盖。

本次不包含：

- Dual LLM 隔离净化（不可信结果不进主模型上下文）——本期只做"标记 + 摘要化 + 上游工具收紧"，不引入隔离子代理。
- 会话级持久化信任状态（选择每轮重算，避免并发同步问题）。
- 跨任务/跨租户共享预算池（预算键限定 task 级与 rolling 窗口级）。
- 预算退款/校准流程（本期为单向扣减）。

## 当前状态与根因

### 信任状态缺失

`ToolPolicyGateway.evaluate()` 对每次调用独立评估（`codeagent_tool_gateway.py:180-241`），输入仅含 schema、RBAC、risk tier。工具返回的外部内容（`web_search_engine`、`fetch_latest_logs`、`readonly_sql_query` 结果）直接进入 Observation 并回流模型上下文，没有"该内容是否可信"的标记；`apply_patch` 等写工具在会话已被外部内容污染后仍按静态策略放行。攻击者只需在一个不可信结果中注入指令，即可诱导模型触发写/执行工具。

### 预算缺失

Gateway 无跨调用累计状态。单次 `apply_patch`/`run_test` 调用各自独立裁决，任务可无限次执行沙箱工具；`waiting_confirmation` 可被反复批准，无累计上限。成本与失控动作只能在事后审计中发现，无法前置拦截。

### 现有可复用基础

- Ledger（`codeagent_tool_calls`）：`status` 状态机、`result_summary`、`normalized_arguments`、`arguments_hash`、`execution_claim_id`（独占执行，`codeagent_tool_call_store.py`）。
- 幂等与恢复：`waiting_confirmation` 暂停态 + 一次性 token + checkpoint（`codeagent_confirmation.py`、`CodeAgentTaskCheckpoint`）。
- 策略 fail-closed：`policy_availability.py`（不可用/解码错误/依赖快照失效/陈旧决策全部拒绝）。
- 任务版本与并发：迁移 `20260806_0008` 的 `task_state_versions` + 状态冲突重试。
- 风险分层：T1（检索/只读）/ T2（外部内容：web_search、logs、ticket）/ T3（写与执行：apply_patch、run_test、run_build、readonly_sql_query），定义于 `codeagent_mcp_tools.py:311-312,381-386`。

## 设计

### 1. 工具结果信任分类（Trusted Data 分类器）

新增 `app/services/codeagent_trusted_data.py`，仿 `codeagent_tools.py` 的 SQL 策略模式：

```text
config/trusted_data_policies.json
{
  "version": "20260811-01",
  "default_result_trust": "untrusted",
  "tools": [
    {
      "tool": "web_search_engine",
      "result_trust": "untrusted",
      "reason": "外部网络内容可携带注入指令"
    },
    {
      "tool": "read_file",
      "conditions": [{"key": "path", "operator": "startsWith", "value": "/mnt/user-data"}],
      "result_trust": "trusted",
      "reason": "用户数据目录内容由任务自身产生"
    }
  ]
}
```

- 分类结果：`trusted` / `untrusted` / `blocked`（替换 Observation 为拒绝文本）。
- 条件 DSL：`{key, value, operator}`，operator 支持 `equal/notEqual/contains/notContains/startsWith/endsWith/regex`；key 支持参数路径与 `[*]` 通配符（如 `emails[*].from`）。
- **默认 fail-closed**：无匹配策略 → `untrusted`（白名单）。
- 加载与校验复用 `policy_availability.py`：版本、解码、依赖快照、陈旧检测失败一律拒绝执行（`PolicyUnavailableError`）。
- 分类结果写入 Ledger 新列 `result_trust`（迁移见 §5），并随 outbox 发布 `tool_result_classified` 事件。

### 2. 会话信任状态重算

新增 `app/services/codeagent_context_trust.py`：

```text
每轮动态决策前:
  context_trust = evaluate_context_trust(task_id)
    1. SELECT tool_call_id, tool_name, status, result_trust
       FROM codeagent_tool_calls
       WHERE task_id = :task  AND status = 'succeeded'
       ORDER BY created_at ASC
    2. 任一 result_trust = 'untrusted' 或 'blocked' → context_is_trusted = False
    3. 记录首个污染边界 first_untrusted = (tool_call_id, tool_name)
```

- **不持久化会话状态**（与 archestra 同选择）：状态可由 Ledger 完整重放，避免与 checkpoint/重试并发同步。
- 单条 SQL + 进程内 per-task 会话缓存（任务活跃期复用，`updated_at` 变化即失效）；随任务结束清理。
- 平台自产文本豁免：仅对 `status='succeeded'` 的调用分类；`deny`/错误/平台拒绝消息不参与（否则平台消息会把会话打成敏感）。

### 3. Gateway 决策扩展

`ToolPolicyGateway` 变更：

```text
ToolPolicyDecision 增加:
  context_is_trusted: bool
  context_boundary_tool_call_id: str | None   # 污染源，指名拒绝理由

evaluate() 流程（现有顺序不变）:
  1. schema / RBAC / risk tier / 参数边界（现状）
  2. context_trust 检查（新增）:
     - 目标工具属于 SENSITIVE_TOOLS（外发/写入/执行集合）且 context_is_trusted=False
       → permission_action 升级:
           T1 allow   → ask
           T2/T3 allow → deny
     - reason = f"会话已被 <tool_name>(<tool_call_id>) 的不可信结果污染"
  3. 预算检查（见 §4，在 deny 之后、ledger 写入之前）
  4. allow | ask | deny（现状）
```

- 工具集合按 `codeagent_mcp_tools.py` 扩展 `SENSITIVE_TOOLS`：`{apply_patch, run_test, run_build, readonly_sql_query}`（写入/执行），后续可配置。
- 升级只发生在"静态策略为 allow"时，`ask`/`deny` 不动；拒绝理由可审计、可展示（污染源 tool_call_id 已有 Ledger 行）。
- `_dynamic_observation`（`codeagent_agent_runtime.py:791`）在 Observation 中附带 `trust` 标记与 `context_sensitive_origin`，供 Verifier 与 WebSocket 事件展示使用。

### 4. 跨工具预算桶

新增 `app/services/codeagent_budget_ledger.py` + 配置 `config/budget_policies.json`：

```text
{
  "version": "20260811-01",
  "buckets": [
    {
      "name": "sandbox-executions",
      "window": "task",                 # task 生命周期 | rolling(小时)
      "limit": 20,
      "unit": "count",                  # count | seconds
      "on_exceed": "require_approval",  # deny | require_approval
      "contributors": [
        {"tools": ["run_test", "run_build", "apply_patch"]}
      ]
    },
    {
      "name": "patch-writes",
      "window": "task",
      "limit": 10,
      "unit": "count",
      "on_exceed": "deny",
      "contributors": [{"tools": ["apply_patch"]}]
    }
  ]
}
```

- **扣减时机**：工具调用经策略裁决为 `allow`/`approved` 后、进入执行前，与 Ledger 状态转换**同事务**（复用 `transition_tool_call` 事务边界）——预算失败则整次调用回滚为 `denied`，不产生半执行。
- **计算来源**：`codeagent_tool_calls` 按 `(task_id, tool_name, status IN ('succeeded','approved'))` 聚合；rolling 窗口按 `created_at` 滑动。
- **并发安全**：扣减用条件更新（`UPDATE ... SET ... WHERE task_state_version = :v` 或 `budget_version` 校验），失败即 `deny`（绝不超过预算执行）；与 `20260806_0008` 的状态版本机制同构。
- **超额动作**：`deny`（硬停）或 `require_approval`（复用 `waiting_confirmation` 暂停态 + 一次性 token；审批只消费一次，恢复后从同一 canonical `tool_call_id` 继续，与现有确认流程完全一致）。
- 审计：outbox 发布 `budget_consumed` / `budget_exceeded` / `budget_approved` 事件。

### 5. 迁移 `20260811_0009`

```text
codeagent_tool_calls
  + result_trust        VARCHAR(16) NULL        -- trusted|untrusted|blocked|sanitized
  + Index(task_id, status, result_trust)        -- 信任重算与预算聚合共用

codeagent_budget_records (新表)
  id, tenant_id, task_id, bucket_name, tool_call_id(FK SET NULL),
  unit, amount, window_key, created_at
  + UniqueConstraint(task_id, bucket_name, window_key, tool_call_id)
  + Index(task_id, bucket_name, created_at)
```

- 存量行 `result_trust` 置 NULL：视为未分类，不参与污染判定（保守：不误伤存量任务，也绝不自动信任）。
- 迁移可降级：删除新列与新表，不影响现有 0007/0008 语义。

### 6. Console 与事件流

- 事件新增：`context_sensitive_boundary`（首个污染点）、`tool_decision_escalated`（allow→ask/deny 含污染源）、`budget_exceeded`、`budget_approved`。
- 确认卡片显示预算超额原因与用量（`used/limit`）。
- 进度页展示会话敏感状态徽标（不渲染结果内容与 token）。

## 不包含（明确排除）

- Dual LLM 隔离净化；信任状态持久化列；跨任务共享预算；预算退款与校准；LLM 概率护栏（分类器全部确定性规则）。

## 配置与 fail-closed

- `trusted_data_policies.json` / `budget_policies.json` 加载统一走 `policy_availability.py`：缺失、解码失败、版本不匹配、依赖快照失效、并发 reload 提交失败 → 全部 `PolicyUnavailableError`（fail closed，拒绝执行，与现有策略一致）。
- 生产强制条件沿用现有约定：写入/执行类工具仍以 `CODEAGENT_SANDBOX_BACKEND=docker` + `WORKSPACE_ISOLATED=true` 为前提；预算与信任状态为 Gateway 层增强，不替代沙箱。

## 测试与验收

- 新增单测（离线，Golden 必须离线运行）：
  - `tests/test_codeagent_trusted_data.py`：分类器、条件 DSL、通配符、默认 untrusted、fail-closed 加载。
  - `tests/test_codeagent_context_trust.py`：重算、首污染边界、平台文本豁免、缓存失效。
  - `tests/test_codeagent_gateway_context_escalation.py`：allow→ask/deny 升级矩阵、拒绝理由指名污染源、T3 不降级。
  - `tests/test_codeagent_budget_ledger.py`：聚合、同事务扣减、并发条件更新、超额 deny/require_approval、恢复路径。
  - `tests/test_codeagent_context_budget_migration.py`：0009 升降级、存量行 NULL 语义。
- Golden 场景扩展（`tests/fixtures/codeagent_golden_scenarios.json`）：敏感会话中的写工具拒绝、预算超额转人工确认，P0 必须 100% 通过，场景覆盖率 ≥ 0.80。
- 全量回归：`python -m compileall app tests alembic && python -m pytest -q`，当前基线 689 passed / 4 skipped 不得下降。

## 切换边界

- 新特性全部走配置开关（`CODEAGENT_CONTEXT_TRUST_ENABLED`、`CODEAGENT_BUDGETS_ENABLED`），默认关闭；存量任务不受影响。
- 开启后为纯增量策略：只对"静态 allow"升级，`ask`/`deny` 语义不变；预算仅在策略通过后扣减。
- 迁移 0009 的 `result_trust` 存量置 NULL 即保守回退路径；回滚迁移即可完全下线新特性。
