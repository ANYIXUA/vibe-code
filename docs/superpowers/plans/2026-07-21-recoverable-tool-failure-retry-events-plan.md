# Recoverable Tool Failure and Retry Events Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 `dynamic-agent-v1` 从低风险只读工具的普通 MCP 执行失败中恢复，同时保证 Worker 重试事件只追加不覆盖，并让控制台准确说明源码路径不存在。

**Architecture:** 在 `AgentRuntime` 内集中判断 observation 是否可恢复，普通路径和 checkpoint 路径共用该判断；在 Worker 边界按数据库中最大 sequence 为每次新运行分配追加区间；前端只基于公开 `error_code` 和 `summary` 生成安全文案。ToolPolicyGateway、Tool Ledger、DatabaseEventSink 的单次运行幂等契约和 SSE 数据结构保持不变。

**Tech Stack:** Python 3.12、FastAPI、SQLAlchemy、pytest、React 18、Vite 5、Node.js 内置 test runner、Docker Compose。

## Global Constraints

- 只允许 `permission_action == "allow"`、风险等级 T0/T1、非确定性沙盒错误的 `status == "failed"` observation 回到 Agent。
- 权限拒绝、非法请求、参数错误、冲突、人工拒绝和确定性沙盒错误继续立即终止。
- T2/T3 工具的普通执行失败不自动恢复。
- Worker 发现任务已有事件时，新运行从 `max(sequence) + 1` 开始。
- 前端不得展示异常堆栈、绝对宿主路径、凭据或内部 raw payload。
- 不改变 `dynamic-agent-v1`、ToolPolicyGateway、Tool Ledger、SSE 协议和 RAG 路由、向量检索、rerank、降级披露规则。
- 所有生产代码修改必须先看到对应回归测试按预期失败。

---

## File Map

- `app/services/codeagent_agent_runtime.py`：定义可恢复 observation 的唯一判断，并在普通执行与 checkpoint 恢复路径复用。
- `tests/test_codeagent_dynamic_loop.py`：覆盖 T1 读取失败后修正、重复调用保护及 T2/T3/沙盒终态不回归。
- `app/workers/codeagent_worker.py`：为已有事件的任务计算追加式起始 sequence。
- `tests/test_codeagent_task_events.py`：覆盖首次运行和已有事件重试的 sequence 分配。
- `frontend/console/src/reportAdapter.js`：把公开 MCP 失败转换为准确的客户可读提示。
- `frontend/console/src/reportAdapter.test.js`：使用 Node.js 内置 test runner 验证控制台文案，不引入新依赖。

---

### Task 1: Recover from low-risk MCP execution failures

**Files:**
- Modify: `app/services/codeagent_agent_runtime.py:141-619`
- Modify: `app/services/codeagent_agent_runtime.py:899-921`
- Test: `tests/test_codeagent_dynamic_loop.py`

**Interfaces:**
- Consumes: `ToolObservation`, `get_tool_risk_tier(tool_name: str) -> str`、`_observation_stop_reason(observation) -> str`。
- Produces: `AgentRuntime._is_recoverable_tool_failure(observation: ToolObservation) -> bool`，普通路径和 checkpoint 路径据此决定继续或终止。

- [ ] **Step 1: Write the failing T1 recovery test**

在 `tests/test_codeagent_dynamic_loop.py` 增加：

```python
def test_dynamic_loop_recovers_after_low_risk_source_path_failure() -> None:
    class ReadFailureThenSuccessGateway(RecordingGateway):
        def execute(self, request):
            self.calls.append(request)
            if len(self.calls) == 1:
                return ToolObservation(
                    tool_call_id=request.tool_call_id,
                    tool_name=request.tool_name,
                    status="failed",
                    permission_action="allow",
                    requires_human_confirm=False,
                    result={"summary": "file_path does not exist: app/routers/codeagent.py"},
                    error_code="MCP_EXECUTION_FAILED",
                    reason="mcp execution failed",
                )
            return ToolObservation(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                status="succeeded",
                permission_action="allow",
                requires_human_confirm=False,
                result={"summary": "source loaded", "path": "app/api/routes/code_agent.py"},
                error_code=None,
                reason="test policy",
            )

    model = FakeModel(
        [
            tool_call(
                "call-wrong",
                "view_source_code",
                {"file_path": "app/routers/codeagent.py", "line_start": 1, "line_end": 200},
            ),
            tool_call(
                "call-correct",
                "view_source_code",
                {"file_path": "app/api/routes/code_agent.py", "line_start": 600, "line_end": 680},
            ),
            finish(evidence_refs=("tool:call-correct",)),
        ]
    )
    gateway = ReadFailureThenSuccessGateway()

    result = AgentRuntime(model=model, gateway=gateway).execute(REQUEST)

    assert result.stop_reason == "completed"
    assert [call.arguments["file_path"] for call in gateway.calls] == [
        "app/routers/codeagent.py",
        "app/api/routes/code_agent.py",
    ]
    assert "file_path does not exist" in str(model.messages[1][-1]["content"])
```

- [ ] **Step 2: Run the test and verify RED**

Run:

```powershell
python -m pytest tests/test_codeagent_dynamic_loop.py::test_dynamic_loop_recovers_after_low_risk_source_path_failure -q
```

Expected: FAIL because the current runtime returns `stop_reason == "failed"` immediately after the first observation.

- [ ] **Step 3: Add the minimal shared recovery predicate**

在 `AgentRuntime` 中增加：

```python
@classmethod
def _is_recoverable_tool_failure(cls, observation: ToolObservation) -> bool:
    return (
        observation.status == "failed"
        and observation.permission_action == "allow"
        and get_tool_risk_tier(observation.tool_name) in {"T0", "T1"}
        and cls._observation_stop_reason(observation) == "failed"
    )
```

将普通执行路径和 checkpoint 恢复路径中的失败判断统一改为：

```python
if observation.status in {
    "permission_denied",
    "invalid_arguments",
    "invalid_request",
    "conflict",
    "failed",
} and not self._is_recoverable_tool_failure(observation):
    stop_reason = self._observation_stop_reason(observation)
    yield self._dynamic_terminal(
        request,
        "failed",
        stop_reason,
        observations,
        decisions,
    )
    return
```

普通路径随后继续调用 `_append_tool_messages(...)`；checkpoint 路径随后继续调用 `_restore_tool_messages(...)`。不要为 T2/T3 工具加入重试。

- [ ] **Step 4: Verify GREEN and existing terminal guards**

Run:

```powershell
python -m pytest tests/test_codeagent_dynamic_loop.py -q
```

Expected: PASS；现有 `permission_denied` 和 `sandbox_patch_conflict` 测试继续通过。

- [ ] **Step 5: Add and run the T2 non-recovery regression**

增加：

```python
def test_dynamic_loop_keeps_t2_execution_failure_terminal() -> None:
    result = AgentRuntime(
        model=FakeModel(
            [tool_call("call-logs", "fetch_latest_logs", {"service_name": "api", "lines": 20})]
        ),
        gateway=RecordingGateway(statuses=["failed"]),
    ).execute(REQUEST)

    assert result.stop_reason == "failed"
```

Run:

```powershell
python -m pytest tests/test_codeagent_dynamic_loop.py -q
```

Expected: PASS。

- [ ] **Step 6: Cover duplicate protection after a recovered failure**

增加：

```python
def test_dynamic_loop_rejects_repeated_low_risk_failure_arguments() -> None:
    gateway = RecordingGateway(statuses=["failed"])
    repeated = {
        "file_path": "app/routers/codeagent.py",
        "line_start": 1,
        "line_end": 200,
    }
    result = AgentRuntime(
        model=FakeModel(
            [
                tool_call("call-wrong-1", "view_source_code", repeated),
                tool_call("call-wrong-2", "view_source_code", repeated),
            ]
        ),
        gateway=gateway,
    ).execute(REQUEST)

    assert result.stop_reason == "duplicate_tool_call"
    assert len(gateway.calls) == 1
```

Run:

```powershell
python -m pytest tests/test_codeagent_dynamic_loop.py::test_dynamic_loop_rejects_repeated_low_risk_failure_arguments -q
```

Expected: PASS after Step 3；第二次相同 fingerprint 在执行 Gateway 前终止。

- [ ] **Step 7: Cover the checkpoint branch with the same predicate**

在测试文件 import 区增加 `from types import SimpleNamespace`，并增加：

```python
def test_dynamic_loop_recovers_low_risk_failure_after_checkpoint_resume() -> None:
    wrong_arguments = {
        "file_path": "app/routers/codeagent.py",
        "line_start": 1,
        "line_end": 200,
    }

    class ResumeFailureThenSuccessGateway(RecordingGateway):
        def execute(self, request):
            self.calls.append(request)
            if len(self.calls) == 1:
                return ToolObservation(
                    tool_call_id=request.tool_call_id,
                    tool_name=request.tool_name,
                    status="failed",
                    permission_action="allow",
                    requires_human_confirm=False,
                    result={"summary": "file_path does not exist: app/routers/codeagent.py"},
                    error_code="MCP_EXECUTION_FAILED",
                    reason="mcp execution failed",
                )
            return ToolObservation(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                status="succeeded",
                permission_action="allow",
                requires_human_confirm=False,
                result={"summary": "source loaded", "path": "app/api/routes/code_agent.py"},
                error_code=None,
                reason="test policy",
            )

    class ResumeRuntime(AgentRuntime):
        def _load_resumable_checkpoint(self, request):
            return (
                SimpleNamespace(checkpoint_version=1),
                SimpleNamespace(
                    tool_call_id="ledger-call",
                    tool_name="view_source_code",
                    normalized_arguments=wrong_arguments,
                    status="succeeded",
                ),
                {
                    "dynamic_decisions": [{"turn": 1}],
                    "dynamic_observations": [
                        {
                            "tool_call_id": "ledger-call",
                            "tool_name": "view_source_code",
                            "model_tool_call_id": "model-call-original",
                        }
                    ],
                },
            )

        def _ledger_arguments(self, request, tool_call_id):
            return dict(wrong_arguments) if tool_call_id == "ledger-call" else None

    model = FakeModel(
        [
            tool_call(
                "call-correct",
                "view_source_code",
                {"file_path": "app/api/routes/code_agent.py", "line_start": 600, "line_end": 680},
            ),
            finish(evidence_refs=("tool:call-correct",)),
        ]
    )
    gateway = ResumeFailureThenSuccessGateway()

    result = ResumeRuntime(model=model, gateway=gateway).execute(REQUEST)

    assert result.stop_reason == "completed"
    assert [call.arguments["file_path"] for call in gateway.calls] == [
        "app/routers/codeagent.py",
        "app/api/routes/code_agent.py",
    ]
    assert "file_path does not exist" in str(model.messages[0][-1]["content"])
```

测试通过公开的 `AgentRuntime.execute(...)` 行为验证，不直接断言源码字符串。Run:

```powershell
python -m pytest tests/test_codeagent_dynamic_loop.py -q
```

Expected: PASS；普通路径与 checkpoint 路径均从 T1 普通执行失败中恢复。

- [ ] **Step 8: Commit Task 1**

```powershell
git add app/services/codeagent_agent_runtime.py tests/test_codeagent_dynamic_loop.py
git commit -m "fix: recover low-risk tool execution failures"
```

---

### Task 2: Append events on every resumed worker run

**Files:**
- Modify: `app/workers/codeagent_worker.py:18-24`
- Modify: `app/workers/codeagent_worker.py:153-174`
- Test: `tests/test_codeagent_task_events.py`

**Interfaces:**
- Consumes: persisted `CodeAgentTaskEvent.sequence` values for one `task.id`。
- Produces: `_event_sink_start_sequence(db, task) -> int`，无历史事件返回 1，有历史事件返回最大值加一。

- [ ] **Step 1: Write the failing append-only sequence test**

在 `tests/test_codeagent_task_events.py` 增加：

```python
def test_worker_appends_events_after_existing_attempt() -> None:
    from app.workers.codeagent_worker import _event_sink_start_sequence

    db = _make_test_db()
    task = _make_task(db)
    create_codeagent_task_event(
        db,
        task,
        {"sequence": 1, "event": "workflow_started", "stage": "workflow", "message": "started"},
    )
    create_codeagent_task_event(
        db,
        task,
        {"sequence": 23, "event": "failed", "stage": "agent_runtime", "message": "failed"},
    )

    assert _event_sink_start_sequence(db, task) == 24
```

- [ ] **Step 2: Run the test and verify RED**

Run:

```powershell
python -m pytest tests/test_codeagent_task_events.py::test_worker_appends_events_after_existing_attempt -q
```

Expected: FAIL with `assert 1 == 24`.

- [ ] **Step 3: Simplify the Worker sequence calculation**

将 `_event_sink_start_sequence` 改为：

```python
def _event_sink_start_sequence(db, task) -> int:
    latest_sequence = (
        db.query(func.max(CodeAgentTaskEvent.sequence))
        .filter(CodeAgentTaskEvent.task_id == task.id)
        .scalar()
    )
    return int(latest_sequence or 0) + 1
```

删除该函数不再使用的 `CodeAgentToolCall` 和 `get_latest_task_checkpoint` import。`DatabaseEventSink` 自身的稳定事件重放逻辑不修改。

- [ ] **Step 4: Add the first-run assertion and verify GREEN**

增加：

```python
def test_worker_starts_first_event_at_sequence_one() -> None:
    from app.workers.codeagent_worker import _event_sink_start_sequence

    db = _make_test_db()
    task = _make_task(db)

    assert _event_sink_start_sequence(db, task) == 1
```

Run:

```powershell
python -m pytest tests/test_codeagent_task_events.py tests/test_codeagent_agent_runtime.py -q
```

Expected: PASS，包括现有 `DatabaseEventSink` 稳定重放幂等测试。

- [ ] **Step 5: Commit Task 2**

```powershell
git add app/workers/codeagent_worker.py tests/test_codeagent_task_events.py
git commit -m "fix: append events across worker retries"
```

---

### Task 3: Show accurate public MCP failure messages

**Files:**
- Modify: `frontend/console/src/reportAdapter.js:66-90`
- Create: `frontend/console/src/reportAdapter.test.js`

**Interfaces:**
- Consumes: public observation `{status, error_code, result: {summary}}`。
- Produces: `createTaskPresentation(...).timeline[].message` 中的安全中文提示。

- [ ] **Step 1: Write the failing frontend tests**

创建 `frontend/console/src/reportAdapter.test.js`：

```javascript
import assert from "node:assert/strict";
import test from "node:test";

import { createTaskPresentation } from "./reportAdapter.js";

function toolFailure(summary) {
  return createTaskPresentation({
    events: [
      {
        event: "tool_call_completed",
        sequence: 22,
        stage: "tool_calling",
        observation: {
          status: "failed",
          tool_name: "view_source_code",
          error_code: "MCP_EXECUTION_FAILED",
          result: { summary },
        },
      },
    ],
  }).timeline[0].message;
}

test("explains a missing source path without calling it a policy failure", () => {
  assert.equal(
    toolFailure("file_path does not exist: app/routers/codeagent.py"),
    "请求的源码路径不存在，该次读取未修改任何文件。",
  );
});

test("uses a safe generic message for other MCP execution failures", () => {
  assert.equal(
    toolFailure("upstream process returned no result"),
    "工具未能返回结果，请查看该步骤的公开错误摘要。",
  );
});
```

- [ ] **Step 2: Run the tests and verify RED**

Run:

```powershell
node --test frontend/console/src/reportAdapter.test.js
```

Expected: both tests FAIL because the current message is `任务未能完成，请查看安全提示后重试。`。

- [ ] **Step 3: Implement safe MCP failure classification**

在 `reportAdapter.js` 增加：

```javascript
function eventFailureSummary(event) {
  return firstText(
    event?.result?.summary,
    event?.observation?.result?.summary,
  );
}
```

在 `friendlyFailure(event)` 的 permission/timeout 分支之后、默认分支之前增加：

```javascript
if (code.includes("mcp_execution_failed")) {
  const summary = eventFailureSummary(event).toLowerCase();
  if (summary.includes("file_path does not exist")) {
    return "请求的源码路径不存在，该次读取未修改任何文件。";
  }
  return "工具未能返回结果，请查看该步骤的公开错误摘要。";
}
```

- [ ] **Step 4: Verify GREEN and build the console**

Run:

```powershell
node --test frontend/console/src/reportAdapter.test.js
npm.cmd --prefix frontend/console run build
```

Expected: 2 tests PASS；Vite build 成功。

- [ ] **Step 5: Commit Task 3**

```powershell
git add frontend/console/src/reportAdapter.js frontend/console/src/reportAdapter.test.js app/static/console
git commit -m "fix: explain recoverable tool failures"
```

---

## Final Verification

- [ ] Run Python compilation and the full suite:

```powershell
python -m compileall app tests alembic
python -m pytest -q
```

Expected: exit code 0；当前收集的 381 项测试加本计划新增测试全部通过。

- [ ] Run the RAG quality gate to prove retrieval behavior is unchanged:

```powershell
python -m app.cli.evaluate_rag --top-k 5 --gate --pretty
```

Expected: `quality_gate.passed == true`。

- [ ] Rebuild and restart the current API/Worker containers:

```powershell
docker compose -p codeagent build api worker
docker compose -p codeagent up -d --no-deps api worker
docker compose -p codeagent ps api worker
```

Expected: `codeagent-api` and `codeagent-worker` are `Up`。

- [ ] Submit the original live request through `POST /api/v1/code-agent/tasks` and inspect `/events`:

```text
接口 /api/v1/code-agent/tasks 报错 422，帮我排查并说明上线风险。
```

Expected:

- task reaches `completed`, or reaches a governed terminal reason unrelated to the first missing source path；
- a missing-path `tool_call_completed` may appear, but it is followed by a later model decision rather than immediate `failed`；
- all event sequence values are strictly increasing；
- `docker logs codeagent-worker` contains no new `EventSequenceConflict`；
- console message for the missing path is “请求的源码路径不存在，该次读取未修改任何文件。”；
- RAG unavailable/degraded disclosure behavior remains unchanged。
