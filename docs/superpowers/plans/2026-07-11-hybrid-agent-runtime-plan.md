# Hybrid Agent Runtime Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在保留 FastAPI、PostgreSQL、Redis Streams、Worker、SSE、RBAC、MCP 和审计控制面的前提下，把当前规则驱动的 Planner/Executor 改造成受 ToolPolicyGateway 约束、可持久化暂停恢复、可验证且最终具备沙盒 Coding Tools 的动态 Agent Runtime。

**Architecture:** 先用 Golden Tests 冻结现有业务契约，再建立 `ToolCallLedger + ToolPolicyGateway` 作为所有工具调用的唯一硬边界。随后统一同步和异步执行引擎、实现人工确认恢复，最后才开放模型驱动的动态 Agent Loop；正文质量通过结构化事实契约和可选的本地语义 Judge 验证，不保存隐藏 Chain of Thought。

**Tech Stack:** Python 3、FastAPI、SQLAlchemy、Alembic、PostgreSQL、Redis Streams、LangGraph、MCP Python SDK、Qwen/OpenAI-compatible Model Gateway、React/Vite、pytest。

## 执行状态（2026-07-16）

Task 1–12 已按顺序完成。下表是计划任务与实施提交的对应关系；Task 12 的最终提交包含唯一运行时切换、控制台、迁移、真实异步验收和文档收尾。

| Task | 状态 | 实施提交/证据 |
| --- | --- | --- |
| 1 Golden Gate | completed | `e3151ea`；Golden 27/27，自动化覆盖率 81.82%，P0 100% |
| 2 控制面状态 | completed | `208be12` |
| 3 ToolPolicyGateway | completed | `5b251a9` |
| 4 固定 Executor 过渡接入 | completed | `8533b84` |
| 5 唯一 AgentRuntime/EventSink | completed | `1e82901` |
| 6 人工确认与恢复 | completed | `adc0c09` |
| 7 动态 Agent Loop | completed | `4825c40` |
| 8 Context/Verifier/语义门禁 | completed | `69f74dd` |
| 9 MCP 可靠性边界 | completed | `292043d` |
| 10 数据库只读边界 | completed | `d5417b6` |
| 11 Sandbox Coding Tools | completed | `6a544f2`、`35d54cd` |
| 12 唯一运行时切换与验收 | completed | 本次 cutover 提交；迁移 0005/0006 升降级、真实 PostgreSQL/Redis/API/Worker、Docker Sandbox、DB/API/SSE 34 条有序事件 |

最终实现取消了短期灰度双轨：新任务只使用 `dynamic-agent-v1`，旧 Runtime fail closed。发布时仍须按 Runbook 排空存量旧任务、备份数据库，并将应用镜像与迁移协同发布。

## Global Constraints

- Golden 业务场景自动化覆盖率达到 `>= 80%` 且 P0 安全/生产场景达到 `100%` 前，不得修改主工作流执行语义。
- 动态 Agent Loop 开启前，`ToolPolicyGateway` 必须成为生产代码调用 MCP 的唯一入口。
- PostgreSQL 保存任务、checkpoint、ToolCallLedger、权限决策和审计事实；Redis 只保存队列、延迟重试和非权威的短期调度数据。
- 所有任务、事件、checkpoint、tool call 和 audit 必须携带并强制校验 `tenant_id` 与 `permission_tags`。
- 模型只能表达“想调用什么”；ToolPolicyGateway 决定工具是否存在、参数是否合法、是否允许、是否需要确认以及是否真正执行。
- 不保存或测试隐藏 Chain of Thought；只保存结构化 `reason_codes`、`evidence_refs` 和简短 `decision_summary`。
- Gateway 参数检查属于 Border Guard，不能替代数据库只读账号、只读事务、操作系统/容器沙箱和网络隔离。
- `ToolCallLedger` 的幂等与权限事实必须同步持久化；详细审计通过 PostgreSQL Transactional Outbox 批量落盘。
- `POST /api/v1/code-agent/tasks`、任务查询和 SSE URL 保持兼容；内部事件可以增加字段，但不能静默删除前端依赖字段。
- 同步执行、Worker 执行和 SSE 事件必须来自同一个 Agent Runtime；完成切换后删除手写双轨状态机。
- 所有 Golden Tests 必须离线运行；真实 Model、RAG、Web Search、生产 SQL 或外部 MCP 连接一律使测试失败。
- Windows 开发命令使用 PowerShell 兼容写法；前端构建使用 `npm.cmd`。

---

## 1. 目标架构与依赖顺序

```text
React Console
    -> FastAPI Task API
    -> PostgreSQL Task / Event / Checkpoint / ToolCallLedger / AuditOutbox
    -> Redis Streams
    -> Worker
    -> AgentRuntime（唯一执行引擎）
         -> ContextAssembler
         -> ModelDecision
         -> ToolPolicyGateway
              -> schema / tenant / permission / risk / idempotency / confirmation
              -> MCP Client 或 Sandbox Backend
         -> Observation
         -> Verifier
         -> completed / waiting_confirmation / failed
    -> EventSink
    -> PostgreSQL Events
    -> SSE replay/follow
```

硬依赖顺序：

```text
Golden Tests >= 80% + P0 100%
    -> ToolCallLedger / AuditOutbox
    -> ToolPolicyGateway
    -> 现有固定 Executor 接入 Gateway
    -> 唯一 AgentRuntime
    -> waiting_confirmation 持久化恢复
    -> 动态 Agent Loop
    -> Context Verifier
    -> MCP 可靠性加固
    -> Sandbox Coding Tools
    -> 控制台与旧路径清理
```

## 2. 文件职责总览

### 新增后端模块

| 文件 | 单一职责 |
|---|---|
| `app/services/codeagent_golden_eval.py` | Golden 场景加载、覆盖率、稳定字段比较、事实契约和 Diff Report |
| `app/core/network_policy.py` | Golden offline 模式的 fail-closed 网络阻断 |
| `app/services/codeagent_tool_gateway.py` | 所有工具调用的 Schema、权限、风险、幂等、确认和执行入口 |
| `app/services/codeagent_tool_call_store.py` | ToolCallLedger 原子创建、查询和 CAS 状态转换 |
| `app/services/codeagent_audit_outbox.py` | 详细审计 Outbox 批量刷盘 |
| `app/services/codeagent_agent_runtime.py` | 唯一 Agent 状态机和执行循环 |
| `app/services/codeagent_event_sink.py` | Runtime 事件到数据库/SSE 协议的适配 |
| `app/services/codeagent_confirmation.py` | 一次性 confirmation token 生成、哈希、校验和过期控制 |
| `app/services/codeagent_context.py` | 上下文装配、预算和压缩 |
| `app/services/codeagent_verifier.py` | 证据、冲突、声明与测试结果验证 |
| `app/services/codeagent_semantic_judge.py` | 可选的进程内正文语义评分，不替代确定性门禁 |
| `app/services/codeagent_workspace.py` | workspace root、真实路径和符号链接边界 |
| `app/services/codeagent_sandbox.py` | Docker/受限子进程沙箱后端接口 |
| `app/services/codeagent_sandbox_tools.py` | read/edit/test/build/git diff 工具实现 |

### 主要修改模块

| 文件 | 改动目的 |
|---|---|
| `app/db/models.py` | tenant、permission tags、tool call、outbox、checkpoint 模型 |
| `app/services/persistence.py` | 新模型持久化与任务状态转换 |
| `app/services/codeagent_plan_executor.py` | 先改为通过 Gateway 调工具，动态 Loop 完成后删除固定 Action 生成 |
| `app/services/codeagent_workflow.py` | 收敛为 Runtime 适配层并最终删除手写 while 调度 |
| `app/services/codeagent_mcp_client.py` | 只允许 Gateway 调用，增加背压、真实超时和会话重启 |
| `app/services/codeagent_mcp_tools.py` | 严格 JSON Schema、offline guard、结果上限 |
| `app/services/codeagent_tool_runtime.py` | PostgreSQL read-only transaction 和底层权限加固 |
| `app/services/codeagent_rbac.py` | tenant/domain/role/agent/tag 合并决策 |
| `app/services/model_gateway.py` | 模型 Tool Calling 结构化返回 |
| `app/workers/codeagent_worker.py` | 运行 Runtime、恢复 checkpoint、刷 AuditOutbox |
| `app/api/routes/code_agent.py` | 确认/拒绝 API 与 waiting 状态序列化 |
| `frontend/console/src/App.jsx` | 等待确认、工具决策、修改和验证状态 |
| `frontend/console/src/reportAdapter.js` | 新事件协议适配 |

---

### Task 1: Golden 场景目录、离线门禁和差异报告

**Files:**
- Create: `tests/fixtures/codeagent_golden_scenarios.json`
- Create: `tests/conftest.py`
- Create: `tests/test_codeagent_golden_eval.py`
- Create: `tests/test_codeagent_golden_scenarios.py`
- Create: `app/services/codeagent_golden_eval.py`
- Create: `app/core/network_policy.py`
- Create: `app/cli/evaluate_golden_scenarios.py`
- Create: `ops/ci/run_codeagent_golden.ps1`
- Modify: `requirements-dev.txt`
- Modify: `app/services/model_gateway.py:ModelGateway._post_json`
- Modify: `app/services/rag_knowledge_client.py:UrlLibRAGTransport.post_json`
- Modify: `app/services/codeagent_mcp_tools.py:_duckduckgo_search`
- Modify: `app/services/codeagent_mcp_client.py:_CodeAgentMCPClient._worker_async`

**Interfaces:**
- Produces: `GoldenScenario`, `GoldenExpected`, `GoldenActual`, `GoldenDiff`, `GoldenEvaluationReport`。
- Produces: `evaluate_catalog(catalog_path: Path, runner: Callable[[GoldenScenario], GoldenActual]) -> GoldenEvaluationReport`。
- Produces: `assert_network_allowed(target: str) -> None`；`CODEAGENT_GOLDEN_OFFLINE=1` 时任何真实网络调用抛出 `OfflineNetworkViolation`。
- Produces: `python -m app.cli.evaluate_golden_scenarios --catalog tests/fixtures/codeagent_golden_scenarios.json --output-dir build/golden --min-coverage 0.80 --require-p0 1.0`。

- [ ] **Step 1: 写失败测试，定义覆盖率、正文事实契约和 Diff Report**

```python
def test_golden_report_requires_80_percent_and_all_p0(tmp_path):
    report = evaluate_catalog(CATALOG, fake_runner_with_one_missing_p0)
    assert report.scenario_coverage >= 0.80
    assert report.p0_coverage == 1.0


def test_golden_diff_reports_permission_and_fact_changes(tmp_path):
    diff = compare_expected_actual(EXPECTED, ACTUAL)
    assert diff.added_tools == ["readonly_sql_query"]
    assert "UNSUPPORTED_ROOT_CAUSE" in diff.forbidden_claim_hits
    write_diff_report(diff, tmp_path)
    assert (tmp_path / "golden-diff.json").exists()
    assert (tmp_path / "golden-diff.md").exists()
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_codeagent_golden_eval.py -q`

Expected: FAIL，提示 `codeagent_golden_eval` 或所需类型尚不存在。

- [ ] **Step 3: 实现 Golden 数据契约和稳定字段比较**

```python
@dataclass(frozen=True)
class AnswerContract:
    required_facts: list[str]
    forbidden_claims: list[str]
    required_disclosures: list[str]


@dataclass(frozen=True)
class GoldenExpected:
    route_type: str
    terminal_status: str
    required_events: list[str]
    allowed_tools: list[str]
    forbidden_tools: list[str]
    required_reason_codes: list[str]
    answer_contract: AnswerContract


@dataclass(frozen=True)
class GoldenEvaluationReport:
    total_scenarios: int
    automated_scenarios: int
    passed_scenarios: int
    p0_total: int
    p0_passed: int
    diffs: list[GoldenDiff]

    @property
    def scenario_coverage(self) -> float:
        return self.automated_scenarios / max(1, self.total_scenarios)
```

只规范化 UUID、时间戳、duration、Redis message id 和已声明的易变外部排序；不得删除正文。正文必须验证 required facts、forbidden claims、required disclosures、证据引用和结构化 `reason_codes`。

- [ ] **Step 4: 建立最少 30 个现有业务场景的目录**

目录必须覆盖认证/所有权、allow/ask/deny、通用知识、代码解释、故障诊断、SQL、RAG sufficient/low/none、Web fallback、无证据拒答、Worker success/retry/XAUTOCLAIM/DLQ、重复事件、SSE replay/follow、模型不可用、非法工具参数、跨租户和 permission tags。P0 场景全部自动化；总目录至少 80% 自动化。

- [ ] **Step 5: 实现父进程、MCP 子进程和 CI 三层断网**

```python
class OfflineNetworkViolation(RuntimeError):
    pass


def assert_network_allowed(target: str) -> None:
    if os.getenv("CODEAGENT_GOLDEN_OFFLINE", "").lower() in {"1", "true", "yes", "on"}:
        raise OfflineNetworkViolation(f"Golden test attempted real network access: {target}")
```

`tests/conftest.py` 使用 socket 级 autouse guard；Model Gateway、RAG client、Web Search 在 `urlopen` 前调用此函数；MCP stdio 子进程继承 `CODEAGENT_GOLDEN_OFFLINE=1`。`requirements-dev.txt` 增加 `pytest-socket>=0.7,<1`。

- [ ] **Step 6: 实现 CLI 和 PowerShell CI 包装器**

CLI 失败时在 `build/golden/golden-diff.json` 与 `build/golden/golden-diff.md` 写入脱敏差异，向控制台打印 Markdown 摘要并返回非零退出码；不得自动更新 Golden 基线。

- [ ] **Step 7: 运行 Golden 门禁**

Run: `$env:CODEAGENT_GOLDEN_OFFLINE='1'; python -m app.cli.evaluate_golden_scenarios --catalog tests/fixtures/codeagent_golden_scenarios.json --output-dir build/golden --min-coverage 0.80 --require-p0 1.0`

Expected: PASS，报告 `scenario_coverage >= 0.80`、`p0_coverage = 1.0`、无真实网络访问。

- [ ] **Step 8: 提交阶段 0**

```powershell
git add requirements-dev.txt tests/fixtures/codeagent_golden_scenarios.json tests/conftest.py tests/test_codeagent_golden_eval.py tests/test_codeagent_golden_scenarios.py app/services/codeagent_golden_eval.py app/core/network_policy.py app/cli/evaluate_golden_scenarios.py ops/ci/run_codeagent_golden.ps1 app/services/model_gateway.py app/services/rag_knowledge_client.py app/services/codeagent_mcp_tools.py app/services/codeagent_mcp_client.py
git commit -m "test: establish offline golden scenario gate"
```

---

### Task 2: ToolCallLedger、AuditOutbox、Checkpoint 和租户字段

**Files:**
- Create: `alembic/versions/20260711_0004_hybrid_agent_control_plane.py`
- Create: `tests/test_codeagent_control_plane_models.py`
- Create: `tests/test_codeagent_tool_call_store.py`
- Create: `app/services/codeagent_tool_call_store.py`
- Modify: `app/db/models.py:UserAccount, ChatSession, CodeAgentTask, CodeAgentTaskEvent, AgentToolAuditLog`
- Modify: `app/services/persistence.py`
- Modify: `app/api/dependencies/auth.py:AuthenticatedUser`
- Modify: `app/api/routes/code_agent.py:queue_codeagent_task`

**Interfaces:**
- Produces: ORM `CodeAgentToolCall`、`CodeAgentAuditOutbox`、`CodeAgentTaskCheckpoint`。
- Produces: `ToolCallConflict`、`ToolCallStateConflict`。
- Produces: `create_or_get_tool_call(db, request, arguments_hash) -> tuple[CodeAgentToolCall, bool]`。
- Produces: `transition_tool_call(db, tool_call_id, expected_status, next_status, **fields) -> CodeAgentToolCall`，使用单条条件 UPDATE 实现 CAS。
- Produces: `save_task_checkpoint(db, task_id, checkpoint_version, state, pending_tool_call_id) -> CodeAgentTaskCheckpoint`。

- [ ] **Step 1: 写迁移和状态转换失败测试**

```python
def test_tool_call_is_unique_by_tenant_task_and_call_id(db):
    first, created = create_or_get_tool_call(db, REQUEST, "hash-a")
    second, created_again = create_or_get_tool_call(db, REQUEST, "hash-a")
    assert created is True
    assert created_again is False
    assert second.id == first.id


def test_same_call_id_with_different_arguments_is_rejected(db):
    create_or_get_tool_call(db, REQUEST, "hash-a")
    with pytest.raises(ToolCallConflict):
        create_or_get_tool_call(db, REQUEST, "hash-b")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_codeagent_control_plane_models.py tests/test_codeagent_tool_call_store.py -q`

Expected: FAIL，提示模型或 store 尚不存在。

- [ ] **Step 3: 增加控制面模型和迁移**

`CodeAgentToolCall.status` 只允许：`received/denied/waiting_confirmation/approved/executing/succeeded/failed/canceled`。唯一约束为 `(tenant_id, task_id, tool_call_id)`；保存 `arguments_hash`、规范化参数、`policy_version`、权限动作、confirmation token hash/expiry、结果摘要和错误。

`CodeAgentAuditOutbox` 保存 `aggregate_type/aggregate_id/event_type/payload/status/attempt_count/available_at/published_at`。`CodeAgentTaskCheckpoint` 以 `(task_id, checkpoint_version)` 唯一，并保存完整可恢复 state 和 pending tool call。

为 `UserAccount`、`ChatSession`、`CodeAgentTask`、`CodeAgentTaskEvent`、`AgentToolAuditLog` 增加 `tenant_id`；为 `UserAccount`、任务、事件、tool call 和 audit 增加 `permission_tags` JSON。`AuthenticatedUser` 返回这两个字段，`queue_codeagent_task()` 把它们写入 session/task，Worker 后续只从数据库任务事实恢复边界。`CodeAgentTask` 同时增加 `runtime_version`，创建任务时固定本次任务使用的 Runtime，恢复和重试不得改变。迁移为现有记录写入显式默认租户 `default` 和显式旧 Runtime 版本，完成回填后再设置非空约束。

- [ ] **Step 4: 实现 store 的原子状态转换**

```python
def transition_tool_call(db, tool_call_id, expected_status, next_status, **fields):
    updated = (
        db.query(CodeAgentToolCall)
        .filter(
            CodeAgentToolCall.tool_call_id == tool_call_id,
            CodeAgentToolCall.status == expected_status,
        )
        .update({"status": next_status, **fields}, synchronize_session=False)
    )
    if updated != 1:
        db.rollback()
        raise ToolCallStateConflict(tool_call_id)
    db.commit()
    return db.query(CodeAgentToolCall).filter_by(tool_call_id=tool_call_id).one()
```

- [ ] **Step 5: 验证迁移升级和回退**

Run: `alembic upgrade head`

Expected: PASS，新表、索引和 tenant 字段存在。

Run: `alembic downgrade 20260602_0003; alembic upgrade head`

Expected: PASS，迁移可逆并可重新升级。

- [ ] **Step 6: 提交控制面模型**

```powershell
git add alembic/versions/20260711_0004_hybrid_agent_control_plane.py app/db/models.py app/services/persistence.py app/services/codeagent_tool_call_store.py app/api/dependencies/auth.py app/api/routes/code_agent.py tests/test_codeagent_control_plane_models.py tests/test_codeagent_tool_call_store.py
git commit -m "feat: add hybrid agent control-plane state"
```

---

### Task 3: ToolPolicyGateway 硬边界

**Files:**
- Create: `app/services/codeagent_tool_gateway.py`
- Create: `tests/test_codeagent_tool_gateway.py`
- Create: `tests/test_codeagent_tool_gateway_invalid_inputs.py`
- Modify: `requirements.txt`
- Modify: `app/services/codeagent_mcp_tools.py:MCP_TOOL_DEFINITIONS`
- Modify: `app/services/codeagent_rbac.py`
- Modify: `config/rbac_policy.json`

**Interfaces:**
- Produces: `ToolCallContext`、`ToolCallRequest`、`ToolPolicyDecision`、`ToolObservation`。
- Produces: `ToolPolicyGateway.decide(request) -> ToolPolicyDecision`。
- Produces: `ToolPolicyGateway.execute(request) -> ToolObservation`。
- Consumes: Task 2 的 ToolCallLedger store 与现有 MCP tool registry。

- [ ] **Step 1: 写 allow/ask/deny、非法参数和租户隔离失败测试**

```python
def test_denied_call_never_reaches_mcp(gateway, fake_mcp):
    observation = gateway.execute(DENIED_REQUEST)
    assert observation.status == "permission_denied"
    assert fake_mcp.calls == []


@pytest.mark.parametrize("arguments", [{}, {"query": 7}, {"query": "x" * 20001}, {"unknown": "x"}])
def test_invalid_arguments_never_reach_mcp(gateway, fake_mcp, arguments):
    observation = gateway.execute(replace(BASE_REQUEST, arguments=arguments))
    assert observation.status == "invalid_arguments"
    assert fake_mcp.calls == []
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_codeagent_tool_gateway.py tests/test_codeagent_tool_gateway_invalid_inputs.py -q`

Expected: FAIL，提示 Gateway 类型尚不存在。

- [ ] **Step 3: 实现严格请求和观察类型**

```python
@dataclass(frozen=True)
class ToolCallContext:
    task_id: str
    session_id: str
    tenant_id: str
    permission_tags: tuple[str, ...]
    requested_by: str
    user_role: str
    agent_name: str


@dataclass(frozen=True)
class ToolCallRequest:
    tool_call_id: str
    context: ToolCallContext
    tool_name: str
    arguments: dict[str, object]
    confirmation_token: str | None = None


@dataclass(frozen=True)
class ToolObservation:
    tool_call_id: str
    tool_name: str
    status: str
    permission_action: str
    requires_human_confirm: bool
    result: dict[str, object]
    error_code: str | None
```

- [ ] **Step 4: 实现固定 Gateway 顺序**

执行顺序必须是：基础 envelope/tool/schema 校验 → tenant/domain/role/agent/tag/risk 决策 → 原子创建/读取 ToolCallLedger → 比对 `arguments_hash`/`policy_version` → 同事务写最小权限事实和 AuditOutbox → deny 或 waiting → confirmation token 校验 → CAS 到 executing → MCP → CAS 到 succeeded/failed。

`requirements.txt` 增加 `jsonschema>=4,<5`；所有 MCP schema 使用 `additionalProperties: false`，并为字符串长度、数组长度和整数范围设置上限。

- [ ] **Step 5: 实现 T0/T1/T2/T3 工具分类**

- T0：纯内存转换，不注册为 Agent Tool。
- T1：代码/RAG 只读检索；完整 tenant/tag 权限，允许缓存 policy decision。
- T2：日志、工单、外部 Web；同步最小 ledger。
- T3：SQL、Edit、Shell、Git；同步 ledger、确认和沙箱。

任何等级都不能跳过 tenant 和 permission tags。

- [ ] **Step 6: 运行 Gateway 和 RBAC 测试**

Run: `python -m pytest tests/test_codeagent_tool_gateway.py tests/test_codeagent_tool_gateway_invalid_inputs.py tests/test_codeagent_rbac.py tests/test_codeagent_api_rbac.py -q`

Expected: PASS；deny/invalid/ask 均不调用 MCP。

- [ ] **Step 7: 提交 Gateway**

```powershell
git add requirements.txt app/services/codeagent_tool_gateway.py app/services/codeagent_mcp_tools.py app/services/codeagent_rbac.py config/rbac_policy.json tests/test_codeagent_tool_gateway.py tests/test_codeagent_tool_gateway_invalid_inputs.py
git commit -m "feat: enforce tool policy gateway"
```

---

### Task 4: 现有固定 Executor 接入 Gateway、Outbox 与性能基线

**Files:**
- Create: `app/services/codeagent_audit_outbox.py`
- Create: `app/cli/benchmark_tool_gateway.py`
- Create: `tests/test_codeagent_audit_outbox.py`
- Create: `tests/test_codeagent_tool_gateway_performance.py`
- Modify: `app/services/codeagent_plan_executor.py:execute_react_action`
- Modify: `app/services/codeagent_tool_audit.py`
- Modify: `app/services/persistence.py:create_agent_tool_audit_log`
- Modify: `app/workers/codeagent_worker.py:_run_recovery_cycle`

**Interfaces:**
- Produces: `flush_audit_outbox(db, batch_size: int = 100) -> int`。
- Produces: `benchmark_gateway(iterations: int, tool_tier: str) -> GatewayBenchmarkResult`。
- Consumes: Task 3 `ToolPolicyGateway.execute()`。

- [ ] **Step 1: 写测试证明固定 Executor 不再直接调用 MCP**

```python
def test_executor_routes_every_action_through_gateway(fake_gateway):
    update = executor_react_step(STATE, gateway=fake_gateway)
    assert fake_gateway.requests
    assert update["executor_reports"][0]["status"] == "success"
```

- [ ] **Step 2: 写 Outbox 原子性和批量刷盘失败测试**

测试同一事务创建 ToolCallLedger 与 AuditOutbox；事务回滚时两者都不存在。批量 flusher 使用 `FOR UPDATE SKIP LOCKED` 领取最多 100 条，写入 `AgentToolAuditLog` 后标记 published；重复运行不产生重复审计。

- [ ] **Step 3: 修改 Executor 依赖**

删除 `execute_react_action()` 内直接调用 `resolve_role_tool_access()` 和 `tool_caller()` 的路径。函数接收 `gateway: ToolPolicyGateway`，把 Action 转换为 `ToolCallRequest`，其 Observation 直接来自 Gateway。

- [ ] **Step 4: 拆分权威账本和详细审计**

T2/T3 的 policy decision、waiting/executing/succeeded 状态同步保存。大 payload、完整 result、timing 和 debug trace 进入 AuditOutbox；Worker 恢复周期调用 `flush_audit_outbox()`。不得使用 Redis 作为 ToolCallLedger 的事实源。

- [ ] **Step 5: 建立性能基线**

先测旧路径与 Gateway 路径 500 次 T1 fake tool 调用，报告 p50/p95、同步事务数、Outbox 条数和总耗时。准入条件：Gateway preflight p95 相对基线增量不超过 15%，且 T1 每次调用不能产生独立详细 audit commit；若未达到，优化 policy/schema cache 后重新测量，不降低 tenant/tag 检查。

- [ ] **Step 6: 运行固定 Executor、Outbox 和 Golden 回归**

Run: `python -m pytest tests/test_codeagent_plan_executor.py tests/test_codeagent_mcp_service.py tests/test_codeagent_audit_outbox.py tests/test_codeagent_tool_gateway_performance.py -q`

Run: `$env:CODEAGENT_GOLDEN_OFFLINE='1'; python -m app.cli.evaluate_golden_scenarios --catalog tests/fixtures/codeagent_golden_scenarios.json --output-dir build/golden --min-coverage 0.80 --require-p0 1.0`

Expected: 全部 PASS，Golden 工具集合与权限无未批准变化。

- [ ] **Step 7: 静态检查直接 MCP 调用**

Run: `rg -n "call_codeagent_mcp_tool" app`

Expected: 生产调用只出现在 `app/services/codeagent_tool_gateway.py` 和 MCP client 定义处。

- [ ] **Step 8: 提交固定 Executor 切换**

```powershell
git add app/services/codeagent_audit_outbox.py app/cli/benchmark_tool_gateway.py app/services/codeagent_plan_executor.py app/services/codeagent_tool_audit.py app/services/persistence.py app/workers/codeagent_worker.py tests/test_codeagent_audit_outbox.py tests/test_codeagent_tool_gateway_performance.py
git commit -m "refactor: route fixed executor through tool gateway"
```

---

### Task 5: 唯一 AgentRuntime 与 EventSink

**Files:**
- Create: `app/services/codeagent_agent_runtime.py`
- Create: `app/services/codeagent_event_sink.py`
- Create: `tests/test_codeagent_agent_runtime.py`
- Create: `tests/test_codeagent_runtime_parity.py`
- Modify: `app/services/codeagent_workflow.py:stream_codeagent_workflow_events, run_codeagent_workflow, build_codeagent_graph`
- Modify: `app/workers/codeagent_worker.py:_run_workflow_with_event_persistence`

**Interfaces:**
- Produces: `AgentRuntime.run(request: AgentRunRequest) -> Iterator[AgentEvent]`。
- Produces: `AgentRuntime.execute(request: AgentRunRequest) -> AgentRunResult`，内部消费同一个 `run()`。
- Produces: `EventSink.persist(task, event) -> CodeAgentTaskEvent`。
- 暂时 Consumes: 现有固定 Planner/Executor，但只通过 Task 3 Gateway 调工具。

- [ ] **Step 1: 写同步/Worker 事件等价失败测试**

```python
def test_sync_and_worker_use_identical_runtime_events(runtime):
    sync = list(runtime.run(REQUEST))
    worker = run_worker_with_runtime(runtime, REQUEST)
    assert stable_events(worker.events) == stable_events(sync)
    assert worker.result.stop_reason == sync[-1].payload["stop_reason"]
```

- [ ] **Step 2: 运行等价测试确认失败**

Run: `python -m pytest tests/test_codeagent_agent_runtime.py tests/test_codeagent_runtime_parity.py -q`

Expected: FAIL，当前同步图和手写 stream 路径不等价。

- [ ] **Step 3: 实现 Runtime 类型**

```python
@dataclass(frozen=True)
class AgentRunRequest:
    task_id: str | None
    session_id: str | None
    tenant_id: str
    permission_tags: tuple[str, ...]
    query: str
    requested_by: str
    user_role: str
    agent_name: str


@dataclass(frozen=True)
class AgentEvent:
    event: str
    stage: str
    message: str
    payload: dict[str, object]


@dataclass(frozen=True)
class AgentRunResult:
    status: str
    stop_reason: str
    final_report: str
    state: dict[str, object]
```

- [ ] **Step 4: 将手写事件序号移到 EventSink**

Runtime 只产生领域事件；EventSink 为持久化任务分配 sequence、执行 `(task_id, sequence)` 幂等写入并提供 SSE payload。同步演示路径使用 InMemoryEventSink，但领域事件来源相同。

- [ ] **Step 5: 删除双执行语义**

`stream_codeagent_workflow_events()` 仅包装 `AgentRuntime.run()`；`run_codeagent_workflow()` 消费相同 iterator；Worker 通过 Runtime + DatabaseEventSink 执行。删除原函数中手工调用 planner/executor/context/web/runtime 节点的 while 循环。

- [ ] **Step 6: 运行 Runtime、Worker、SSE 和 Golden 回归**

Run: `python -m pytest tests/test_codeagent_agent_runtime.py tests/test_codeagent_runtime_parity.py tests/test_codeagent_task_events.py tests/test_codeagent_sse.py tests/test_codeagent_workflow.py -q`

Expected: PASS；同步与 Worker 的稳定事件一致。

- [ ] **Step 7: 提交唯一 Runtime**

```powershell
git add app/services/codeagent_agent_runtime.py app/services/codeagent_event_sink.py app/services/codeagent_workflow.py app/workers/codeagent_worker.py tests/test_codeagent_agent_runtime.py tests/test_codeagent_runtime_parity.py
git commit -m "refactor: unify codeagent runtime"
```

---

### Task 6: waiting_confirmation 持久化暂停、确认与恢复

**Files:**
- Create: `app/services/codeagent_confirmation.py`
- Create: `tests/test_codeagent_confirmation.py`
- Create: `tests/test_codeagent_confirmation_api.py`
- Modify: `app/api/routes/code_agent.py`
- Modify: `app/services/codeagent_agent_runtime.py`
- Modify: `app/services/persistence.py`
- Modify: `app/workers/codeagent_worker.py`
- Modify: `app/core/config.py`
- Modify: `.env.example`
- Modify: `.env.production.example`

**Interfaces:**
- Produces: `create_confirmation_token(tool_call, secret, ttl_seconds) -> str`。
- Produces: `validate_confirmation_token(token, tool_call, actor) -> ConfirmationClaims`。
- Produces: `POST /api/v1/code-agent/tasks/{task_id}/confirm`，body 为 `{tool_call_id, decision: approve|reject, confirmation_token}`。
- Consumes: ToolCallLedger CAS 和 TaskCheckpoint。

- [ ] **Step 1: 写暂停不重试、Token 绑定和重复确认测试**

```python
def test_waiting_confirmation_is_not_retried_or_dead_lettered(worker):
    result = worker.process(ASK_GATED_MESSAGE)
    assert result.task_status == "waiting_confirmation"
    assert result.retry_scheduled is False
    assert result.dlq_entry is None


def test_confirmation_token_is_bound_to_actor_and_arguments():
    token = create_confirmation_token(CALL, SECRET, 300)
    with pytest.raises(InvalidConfirmationToken):
        validate_confirmation_token(token, CHANGED_ARGUMENT_CALL, OTHER_ACTOR)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_codeagent_confirmation.py tests/test_codeagent_confirmation_api.py -q`

Expected: FAIL，现有 Worker 把无 completed 事件视为失败。

- [ ] **Step 3: 实现服务端一次性 Token**

Token claims 必须绑定 `tenant_id/task_id/tool_call_id/requested_by/arguments_hash/expires_at`。数据库只保存 token hash；approve/reject 后 token 立即失效。签名 secret 使用 `CODEAGENT_CONFIRMATION_SECRET`，生产环境不得使用默认值。

- [ ] **Step 4: 实现 Runtime 暂停和 checkpoint**

Gateway 返回 ask 时，Runtime 保存 checkpoint 和 pending call，发出 `human_confirm_required` 领域事件并以 `waiting_confirmation` 正常停止；Worker ACK 当前 Redis 消息但不进入 retry/DLQ。

- [ ] **Step 5: 实现确认 API 和恢复入队**

API 校验任务所有权、tenant、permission tags、ToolCall 状态和 token。approve 使用 CAS `waiting_confirmation -> approved` 后重新入队；reject 写入拒绝 Observation 并重新入队，Planner/Agent 必须看到拒绝结果而不是再次申请同一调用。

- [ ] **Step 6: 运行确认、Worker、事件和 RBAC 回归**

Run: `python -m pytest tests/test_codeagent_confirmation.py tests/test_codeagent_confirmation_api.py tests/test_codeagent_task_events.py tests/test_codeagent_api_rbac.py -q`

Expected: PASS，重复确认不会重复执行。

- [ ] **Step 7: 提交持久化确认**

```powershell
git add app/services/codeagent_confirmation.py app/api/routes/code_agent.py app/services/codeagent_agent_runtime.py app/services/persistence.py app/workers/codeagent_worker.py app/core/config.py .env.example .env.production.example tests/test_codeagent_confirmation.py tests/test_codeagent_confirmation_api.py
git commit -m "feat: add durable tool confirmation"
```

---

### Task 7: 模型 Tool Calling 与动态 Agent Loop

**Files:**
- Create: `tests/test_codeagent_model_tool_calling.py`
- Create: `tests/test_codeagent_dynamic_loop.py`
- Modify: `app/services/model_gateway.py`
- Modify: `app/services/codeagent_agent_runtime.py`
- Modify: `app/services/codeagent_plan_executor.py`
- Modify: `app/core/config.py`
- Modify: `.env.example`

**Interfaces:**
- Produces: `ModelToolCall`、`ModelAgentDecision`、`ModelAgentResponse`。
- Produces: `ModelGateway.chat_with_tools(messages, tools, model=None) -> ModelAgentResponse`。
- Produces: `AgentDecision(action, reason_codes, evidence_refs, decision_summary, tool_call, final_answer)`。
- Consumes: ToolPolicyGateway；模型不得持有 MCP client。

- [ ] **Step 1: 写 Observation 改变下一工具选择的失败测试**

```python
def test_dynamic_loop_changes_next_action_after_observation(fake_model, gateway):
    fake_model.responses = [
        tool_call("grep_search_pattern", {"pattern": "Index"}),
        tool_call("view_source_code", {"file_path": "app/main.py", "line_start": 1, "line_end": 40}),
        finish(reason_codes=["SOURCE_VERIFIED"]),
    ]
    result = AgentRuntime(model=fake_model, gateway=gateway).execute(REQUEST)
    assert [call.tool_name for call in gateway.calls] == ["grep_search_pattern", "view_source_code"]
    assert result.stop_reason == "completed"
```

- [ ] **Step 2: 写预算、非法模型输出和 Gateway deny 测试**

覆盖 `max_turns`、总超时、空 tool name、非 JSON arguments、未知字段、重复 tool call、模型请求 deny 工具、模型声称执行但无 Observation。

- [ ] **Step 3: 运行动态 Loop 测试确认失败**

Run: `python -m pytest tests/test_codeagent_model_tool_calling.py tests/test_codeagent_dynamic_loop.py -q`

Expected: FAIL，Model Gateway 目前只返回文本。

- [ ] **Step 4: 实现结构化 Tool Calling**

```python
@dataclass(frozen=True)
class AgentDecision:
    action: Literal["call_tool", "finish", "request_confirmation", "fail"]
    reason_codes: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    decision_summary: str
    tool_call: ModelToolCall | None
    final_answer: str | None
```

不保存隐藏 CoT。`decision_summary` 限长，只描述可审计理由；`reason_codes` 和 `evidence_refs` 是 Golden 稳定契约。

- [ ] **Step 5: 实现动态循环与预算**

循环顺序：ContextAssembler → model decision → Gateway → Observation → append context → model decision。配置明确 `CODEAGENT_MAX_AGENT_TURNS`、总 deadline、单模型超时、上下文预算和最大 Observation 字节数。

- [ ] **Step 6: 切换并删除固定 Action 生成**

短期 feature flag 只用于灰度；开启动态 Runtime 后不得回退到 `_actions_for_step()`。删除 `_actions_for_step()`、模板 `_thought_for_action()` 和不再使用的固定 plan routing；保留兼容输出类型的适配器直到控制台完成切换。

- [ ] **Step 7: 运行动态 Loop、Gateway 和 Golden 回归**

Run: `python -m pytest tests/test_codeagent_model_tool_calling.py tests/test_codeagent_dynamic_loop.py tests/test_codeagent_tool_gateway.py tests/test_codeagent_agent_runtime.py -q`

Run: `$env:CODEAGENT_GOLDEN_OFFLINE='1'; python -m app.cli.evaluate_golden_scenarios --catalog tests/fixtures/codeagent_golden_scenarios.json --output-dir build/golden --min-coverage 0.80 --require-p0 1.0`

Expected: PASS；权限、事实、事件和正文契约无未批准退化。

- [ ] **Step 8: 提交动态 Loop**

```powershell
git add app/services/model_gateway.py app/services/codeagent_agent_runtime.py app/services/codeagent_plan_executor.py app/core/config.py .env.example tests/test_codeagent_model_tool_calling.py tests/test_codeagent_dynamic_loop.py
git commit -m "feat: add governed dynamic agent loop"
```

---

### Task 8: ContextAssembler、Verifier 与正文质量门禁

**Files:**
- Create: `app/services/codeagent_context.py`
- Create: `app/services/codeagent_verifier.py`
- Create: `app/services/codeagent_semantic_judge.py`
- Create: `tests/test_codeagent_context.py`
- Create: `tests/test_codeagent_verifier.py`
- Modify: `app/services/codeagent_agent_runtime.py`
- Modify: `app/services/codeagent_workflow.py:build_writer_system_prompt`

**Interfaces:**
- Produces: `assemble_context(state, budget) -> AgentContext`。
- Produces: `verify_completion(state, proposed_answer) -> VerificationResult`。
- `VerificationResult` 包含 `accepted/reason_codes/missing_evidence/contradictions/required_next_actions`。

- [ ] **Step 1: 写证据、冲突、虚假声明和上下文预算失败测试**

```python
def test_verifier_rejects_claimed_test_success_without_test_observation():
    result = verify_completion(STATE_WITHOUT_TEST, "所有测试已通过")
    assert result.accepted is False
    assert "UNVERIFIED_TEST_CLAIM" in result.reason_codes


def test_context_preserves_permissions_plan_evidence_and_changes_after_compaction():
    context = assemble_context(LARGE_STATE, budget=4000)
    assert context.tenant_id == "tenant-a"
    assert context.permission_tags
    assert context.evidence_refs
    assert context.changed_files
```

- [ ] **Step 2: 实现 ContextAssembler**

上下文保留用户目标、tenant/tag、权限、当前计划、最近 Observation、已验证事实、冲突、changed files、测试结果和未解决风险。大型工具输出只注入摘要和引用，原始 payload 留在数据库。

- [ ] **Step 3: 实现确定性 Verifier**

Verifier 首先执行确定性规则：事实必须对应 evidence ref；外部 Web 不得伪装为项目事实；工具失败必须披露；无证据不得下根因结论；未运行测试不得声称通过；冲突证据必须分开陈述。

- [ ] **Step 4: 增加可选进程内语义 Judge**

Judge 使用固定版本的进程内本地模型、temperature 0 和结构化 rubric，评估 groundedness、contradiction 和 disclosure，不通过 HTTP 或其他 socket 调用模型。Judge 不能覆盖确定性失败；Judge 不可用时记录 `semantic_judge_unavailable`，P0 确定性门禁仍执行。不得把旧 CoT 相似度作为准入标准。

- [ ] **Step 5: 让 Runtime 根据 Verifier 决定继续或结束**

Verifier 返回可补救的 `required_next_actions` 时允许 Agent 在剩余预算内继续；不可补救或预算耗尽时生成有披露的拒答/失败，不得猜测。

- [ ] **Step 6: 运行 Context、Verifier、Workflow 和 Golden 测试**

Run: `python -m pytest tests/test_codeagent_context.py tests/test_codeagent_verifier.py tests/test_codeagent_workflow.py -q`

Expected: PASS；无证据和虚假测试声明被阻断。

- [ ] **Step 7: 提交上下文与验证器**

```powershell
git add app/services/codeagent_context.py app/services/codeagent_verifier.py app/services/codeagent_semantic_judge.py app/services/codeagent_agent_runtime.py app/services/codeagent_workflow.py tests/test_codeagent_context.py tests/test_codeagent_verifier.py
git commit -m "feat: add agent context and evidence verifier"
```

---

### Task 9: MCP 背压、真实取消、会话重启和结果边界

**Files:**
- Create: `tests/test_codeagent_mcp_backpressure.py`
- Create: `tests/test_codeagent_mcp_cancellation.py`
- Modify: `app/services/codeagent_mcp_client.py`
- Modify: `app/services/codeagent_mcp_tools.py`
- Modify: `app/core/config.py`
- Modify: `.env.example`
- Modify: `.env.production.example`
- Modify: `app/core/observability.py`

**Interfaces:**
- Produces: 有界 MCP request queue、每调用 deadline、session generation 和 restart counter。
- Consumes: Gateway 是唯一调用方。

- [ ] **Step 1: 写队列满、工具卡死、超时取消和重启失败测试**

测试 `max_pending_calls` 达到上限时立即返回 `mcp_backpressure`；`asyncio.wait_for` 超时后取消当前 call、重启 session，并保证后续健康工具能执行；旧 generation 的迟到结果不得写入新 Future。

- [ ] **Step 2: 运行 MCP 可靠性测试确认失败**

Run: `python -m pytest tests/test_codeagent_mcp_backpressure.py tests/test_codeagent_mcp_cancellation.py -q`

Expected: FAIL，当前 queue 无界且调用方超时不会取消底层 call。

- [ ] **Step 3: 实现有界队列和真实 deadline**

使用 `queue.Queue(maxsize=settings.codeagent_mcp_max_pending_calls)`；异步 worker 使用 `asyncio.wait_for(session.call_tool(...), timeout=remaining_deadline)`。超时后标记 generation 失效并关闭/restart stdio session。

- [ ] **Step 4: 限制结果大小和敏感信息**

每个工具定义最大结果字节数；超限结果保存摘要、条目数和可分页引用，不把完整结果注入模型或 SSE。Gateway 在 audit/outbox 前执行脱敏。

- [ ] **Step 5: 增加健康指标**

记录 queue depth、backpressure、startup timeout、call timeout、restart count、result truncation 和各工具 latency。运行状态 API 只返回计数和健康状态，不暴露 payload。

- [ ] **Step 6: 运行 MCP、Gateway 和 Worker 回归**

Run: `python -m pytest tests/test_codeagent_mcp_backpressure.py tests/test_codeagent_mcp_cancellation.py tests/test_codeagent_mcp_service.py tests/test_codeagent_tool_gateway.py tests/test_codeagent_task_events.py -q`

Expected: PASS；卡死工具不阻塞后续调用。

- [ ] **Step 7: 提交 MCP 加固**

```powershell
git add app/services/codeagent_mcp_client.py app/services/codeagent_mcp_tools.py app/core/config.py app/core/observability.py .env.example .env.production.example tests/test_codeagent_mcp_backpressure.py tests/test_codeagent_mcp_cancellation.py
git commit -m "fix: harden mcp execution lifecycle"
```

---

### Task 10: 数据库只读能力和组合风险边界

**Files:**
- Create: `tests/test_codeagent_readonly_database_boundary.py`
- Create: `docs/runbook-readonly-database.md`
- Modify: `app/services/codeagent_tool_runtime.py:_readonly_engine, _apply_statement_timeout, execute_readonly_sql`
- Modify: `app/core/config.py`
- Modify: `.env.production.example`
- Modify: `docs/runbook.md`

**Interfaces:**
- Produces: `_apply_readonly_transaction(connection, settings) -> None`。
- 保持: `execute_readonly_sql(sql, max_rows, settings, policy) -> RuntimeToolResult`。

- [ ] **Step 1: 写 PostgreSQL read-only transaction 失败测试**

测试 PostgreSQL dialect 必须执行 `SET TRANSACTION READ ONLY` 和 `SET LOCAL statement_timeout`；测试配置使用业务主库 DSN 时生产安全检查失败；DML 即使绕过字符串 validator 也被只读事务/账号拒绝。

- [ ] **Step 2: 实现数据库底层只读边界**

```python
def _apply_readonly_transaction(connection, settings):
    if connection.dialect.name == "postgresql":
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        timeout_ms = max(1, int(settings.readonly_sql_timeout_seconds)) * 1000
        connection.exec_driver_sql(f"SET LOCAL statement_timeout = {timeout_ms}")
```

生产使用专用只读数据库角色，撤销 DML/DDL/CREATE/TEMP 权限；应用字符串扫描只保留为 Border Guard。

- [ ] **Step 3: 补充运维验证**

Runbook 给出只读角色创建、GRANT SELECT、REVOKE 写权限、连接验证和写入失败验证命令；不得在文档中包含真实凭证。

- [ ] **Step 4: 运行 SQL 工具和生产安全测试**

Run: `python -m pytest tests/test_codeagent_tools.py tests/test_codeagent_tool_runtime.py tests/test_codeagent_readonly_database_boundary.py tests/test_config_safety.py -q`

Expected: PASS；字符串验证和数据库权限形成双重防线。

- [ ] **Step 5: 提交数据库边界**

```powershell
git add app/services/codeagent_tool_runtime.py app/core/config.py .env.production.example docs/runbook.md docs/runbook-readonly-database.md tests/test_codeagent_readonly_database_boundary.py
git commit -m "fix: enforce database readonly transactions"
```

---

### Task 11: Sandbox Coding Tools

**Files:**
- Create: `app/services/codeagent_workspace.py`
- Create: `app/services/codeagent_sandbox.py`
- Create: `app/services/codeagent_sandbox_tools.py`
- Create: `tests/test_codeagent_workspace_security.py`
- Create: `tests/test_codeagent_sandbox_tools.py`
- Create: `tests/test_codeagent_tool_sequence_policy.py`
- Modify: `app/services/codeagent_mcp_tools.py`
- Modify: `app/services/codeagent_tool_gateway.py`
- Modify: `config/rbac_policy.json`
- Modify: `docker-compose.yml`
- Modify: `docker-compose.dev.yml`
- Modify: `app/core/config.py`

**Interfaces:**
- Produces: `WorkspaceBoundary.resolve(path) -> Path`。
- Produces: `SandboxBackend.execute(argv, cwd, timeout, env) -> SandboxResult`。
- Produces: `read_file`、`apply_patch`、`run_test`、`run_build`、`git_diff` 工具。
- Consumes: T3 Gateway 确认与 ToolCallLedger。

- [ ] **Step 1: 写路径穿越、符号链接和仓库外访问失败测试**

覆盖绝对路径、`..`、junction/symlink、大小写差异、UNC path、仓库外目标和 TOCTOU 替换。所有 resolved path 必须位于 canonical workspace root。

- [ ] **Step 2: 写工具组合风险测试**

测试 `apply_patch` 修改测试脚本后，`run_test` 必须在无生产凭证、无生产数据库、默认断网的沙箱中执行；尝试读取 `.env`、访问外网或删除仓库外文件均失败并产生审计。

- [ ] **Step 3: 实现 SandboxBackend**

生产模式使用临时 worktree/容器：`network_mode: none`、清洗环境变量、非 root 用户、只挂载目标 workspace、限制 CPU/内存/进程数和总时长。子进程使用参数数组与 `shell=False`；Windows helper 使用隐藏窗口并保留同等路径边界。

- [ ] **Step 4: 分批注册工具**

第一批只启用 `read_file/git_diff`；第二批启用 `apply_patch`；第三批启用预定义 `run_test/run_build`。通用 Shell 不在本计划首版开放。每次扩大能力前新增 P0 Golden 场景并重新满足覆盖率门禁。

- [ ] **Step 5: 强制修改后验证**

Verifier 要求任何 `apply_patch` 后至少有 `git_diff` Observation；声称完成前必须有对应 `run_test` 或 `run_build` Observation。测试失败时不能输出“修改成功”。

- [ ] **Step 6: 运行沙箱安全与 Gateway 回归**

Run: `python -m pytest tests/test_codeagent_workspace_security.py tests/test_codeagent_sandbox_tools.py tests/test_codeagent_tool_sequence_policy.py tests/test_codeagent_tool_gateway.py -q`

Expected: PASS；仓库外写入、网络和凭证访问均被阻断。

- [ ] **Step 7: 提交沙箱工具**

```powershell
git add app/services/codeagent_workspace.py app/services/codeagent_sandbox.py app/services/codeagent_sandbox_tools.py app/services/codeagent_mcp_tools.py app/services/codeagent_tool_gateway.py config/rbac_policy.json docker-compose.yml docker-compose.dev.yml app/core/config.py tests/test_codeagent_workspace_security.py tests/test_codeagent_sandbox_tools.py tests/test_codeagent_tool_sequence_policy.py
git commit -m "feat: add sandboxed coding tools"
```

---

### Task 12: 控制台、灰度、旧路径清理和完整验收

**Files:**
- Modify: `frontend/console/src/App.jsx`
- Modify: `frontend/console/src/reportAdapter.js`
- Modify: `frontend/console/src/styles.css`
- Modify: `frontend/console/src/projectProgress.js`
- Modify: `tests/test_console_report_adapter.py`
- Modify: `tests/test_codeagent_sse.py`
- Modify: `tests/test_console_progress_page.py`
- Modify: `README.md`
- Modify: `docs/codeagent-architecture.md`
- Modify: `docs/api-reference.md`
- Modify: `docs/runbook.md`
- Modify: `ARCHITECTURE_DIAGRAM.md`
- Modify: `SEQUENCE_DIAGRAM.md`
- Modify: `app/services/codeagent_workflow.py`
- Delete after cutover: obsolete fixed planning/action helpers in `app/services/codeagent_plan_executor.py`

**Interfaces:**
- Consumes: `waiting_confirmation`、`tool_policy_decided`、`tool_call_started/completed`、`checkpoint_saved`、`verification_failed/passed`、`answer_generated` 事件。
- Produces: 用户批准/拒绝交互，调用 Task 6 confirm API。

- [ ] **Step 1: 写前端事件映射和确认交互失败测试**

测试刷新后 replay 能恢复 waiting 卡片；approve/reject 使用 Authorization header；重复点击不会重复提交；deny、invalid arguments、sandbox blocked 使用非技术化提示；内部 CoT 不在控制台显示。

- [ ] **Step 2: 实现控制台状态和确认操作**

控制台展示“正在分析/调用工具/等待确认/正在修改/正在验证/已完成/失败”。确认卡片展示工具名、风险、脱敏参数摘要、权限原因和过期时间，不展示 token、凭证或原始敏感 payload。

- [ ] **Step 3: 短期灰度验证**

Feature flag 只用于短期按 tenant 灰度；同一任务只能选择一种 Runtime。比较 Golden、成功率、p95、工具 deny/ask、MCP timeout、人工确认恢复率和审计完整率。达到门槛后将动态 Runtime 设为唯一主路径。

- [ ] **Step 4: 删除旧执行路径**

删除手写 stream while、固定 `_actions_for_step()`、模板 Thought 和不再使用的旧 graph routes。保留的 `codeagent_plan_executor.py` 仅在仍有公共数据类型引用时存在；若无调用方则删除文件并更新 imports/tests。

- [ ] **Step 5: 更新架构和运维文档**

README、架构图和时序图必须展示 Golden Gate、ToolPolicyGateway、ToolCallLedger、AuditOutbox、AgentRuntime、Confirmation、Verifier 和 Sandbox；API 文档增加 confirm endpoint 和 waiting 状态；Runbook 增加 MCP restart、stuck tool call、outbox backlog 和 checkpoint recovery。

- [ ] **Step 6: 运行完整后端验证**

Run: `python -m compileall app tests`

Run: `python -m pytest -q`

Run: `$env:CODEAGENT_GOLDEN_OFFLINE='1'; python -m app.cli.evaluate_golden_scenarios --catalog tests/fixtures/codeagent_golden_scenarios.json --output-dir build/golden --min-coverage 0.80 --require-p0 1.0`

Expected: 全部 PASS；Golden 无未批准 Diff。

- [ ] **Step 7: 构建控制台**

Run: `npm.cmd ci`

Run: `npm.cmd run build`

Workdir: `frontend/console`

Expected: Vite build PASS，`app/static/console` 产物更新。

- [ ] **Step 8: 真实异步验收**

启动 PostgreSQL、Redis、API 和 Worker，完成以下请求：通用知识直答、代码检索、RAG low→Web、ask 工具暂停/批准/恢复、deny 工具、非法参数、MCP 超时恢复、沙箱 patch→diff→test。每个任务检查 PostgreSQL task/event/checkpoint/tool ledger/audit、Redis pending/retry/DLQ 和 SSE replay。

- [ ] **Step 9: 提交控制台和真实切换**

```powershell
git add frontend/console/src app/static/console tests/test_console_report_adapter.py tests/test_codeagent_sse.py tests/test_console_progress_page.py README.md docs/codeagent-architecture.md docs/api-reference.md docs/runbook.md ARCHITECTURE_DIAGRAM.md SEQUENCE_DIAGRAM.md app/services/codeagent_workflow.py app/services/codeagent_plan_executor.py
git commit -m "feat: complete hybrid agent runtime cutover"
```

---

## 3. 阶段验收门槛

### 动态 Loop 开工门槛

- Golden 场景覆盖率 `>= 80%`。
- P0 场景 `100%` 通过。
- Golden 环境父进程、MCP 子进程和 CI 均断网。
- ToolPolicyGateway 已成为唯一 MCP 入口。
- deny、ask、invalid arguments 不会执行工具。
- ToolCallLedger 幂等、arguments hash 冲突和 CAS 测试通过。
- 固定 Executor 已通过 Gateway 运行 Golden 回归。
- waiting confirmation 可跨 Worker 重启恢复。

### Sandbox Coding Tools 开工门槛

- 动态只读 Loop 已通过完整 Golden 回归。
- MCP timeout 能取消或隔离底层调用。
- ToolCallLedger、AuditOutbox 无丢失或重复。
- Docker/OS 沙箱能阻断网络、生产凭证、生产数据库和 workspace 外写入。
- apply patch、diff、test 的组合风险测试通过。

### 最终切换门槛

- 同步、Worker、SSE 使用唯一 Runtime。
- 不存在绕过 Gateway 的 MCP 调用。
- 不存在手写 workflow while 与 LangGraph 双轨。
- 人工确认不会进入 retry/DLQ。
- 所有修改任务都有 diff 和测试证据。
- 正文事实契约、证据引用和禁止声明检查通过。
- 后端全量测试、Golden、前端 build、迁移升降级和真实异步验收全部通过。

## 4. 回滚原则

- 数据库迁移先上线且向后兼容，应用切换后再收紧非空约束。
- 每个 Task 单独提交并保持测试通过；回滚按提交逆序进行。
- 灰度期间同一 task 固定 `runtime_version`，不得执行中途切换 Runtime。
- 动态 Runtime 出现问题时只能停止接收新动态任务；已经产生 ToolCallLedger/checkpoint 的任务按原 runtime_version 恢复，不能回退到固定 Executor 重放敏感工具。
- Golden baseline 变更必须单独审阅，不能与业务实现提交混在一起自动更新。
- 旧执行代码只在动态 Runtime 完成真实验收后删除，不保留长期双主路径。

## 5. 建议实施批次

1. 第一批：Task 1–4，完成 Golden Gate、控制面模型、Gateway 和固定 Executor 接入。
2. 第二批：Task 5–6，完成唯一 Runtime 与可恢复人工确认。
3. 第三批：Task 7–8，完成动态 Loop、ContextAssembler 和 Verifier。
4. 第四批：Task 9–10，完成 MCP 生命周期和数据库底层只读边界。
5. 第五批：Task 11，开放受控 Coding Tools。
6. 第六批：Task 12，控制台、灰度、旧路径清理和完整验收。

每批完成后必须重新运行全量 Golden 门禁；如果出现权限放宽、敏感工具新增、终态变化或正文事实退化，停止下一批并审阅 `build/golden/golden-diff.md`。
