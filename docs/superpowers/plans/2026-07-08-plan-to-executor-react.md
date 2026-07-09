# Plan-to-Executor ReAct Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the current rule-driven CodeAgent workloop with explicit Planner and Executor roles, where Executor runs bounded ReAct traces for one PlanStep at a time.

**Architecture:** Keep the existing API, Redis worker, PostgreSQL task/event persistence, SSE stream, MCP service, RBAC, and DeepResearch gate stable. Add focused Planner/Executor helpers in `app/services/codeagent_plan_executor.py`, then wire `app/services/codeagent_workflow.py` to use `planner -> executor_react -> planner` internally while preserving old result fields and compatible event names.

**Tech Stack:** Python 3, FastAPI service modules, LangGraph `StateGraph`, pytest, existing MCP stdio tool client, React console event mapping.

## Global Constraints

- Keep `POST /api/v1/code-agent/tasks`, Redis Streams, PostgreSQL task events, SSE replay, Agent Profile, RBAC, MCP tools, DeepResearch evidence gate, code index, readonly SQL controls, and `/console/` entrypoints stable.
- Direct `general_knowledge` questions must still route to `direct_llm` and must not trigger project retrieval or tools.
- Every Executor action must produce a real Observation from the MCP/tool gateway; no fabricated evidence.
- `readonly_sql_query`, `log_query`, `ticket_query`, and other `ask` tools must stop with `human_confirm_required` unless a confirmed execution path exists.
- Insufficient DeepResearch evidence must block final answer generation unless the route is explicitly `direct_llm`.
- Existing uncommitted workspace changes must be preserved. Every commit command stages only the paths listed for that task.

---

## File Structure

- Create `app/services/codeagent_plan_executor.py`: PlanStep contracts, Planner decisions, deterministic plan creation, ReAct action selection, governed action execution, ExecutorReport aggregation.
- Modify `app/services/codeagent_workflow.py`: import the new helpers, replace `intent_router -> agent_core <-> execute_mcp_tool` with `planner -> executor_react -> planner`, and update streaming/result payloads.
- Modify `app/services/codeagent_rbac.py`: make MCP infrastructure tools visible to RBAC readiness and domains.
- Modify `app/services/opencode_agent_config.py`, `opencode.json`, `config/rbac_policy.json`: add MCP infrastructure tools to Agent/RBAC policy where they are currently implicitly used.
- Modify `frontend/console/src/App.jsx`: classify `executor` and `react_*` events while retaining old stage cards.
- Test `tests/test_codeagent_plan_executor.py`: unit tests for plan creation, action gateway, Executor stops, Planner decisions.
- Modify `tests/test_codeagent_workflow.py`: integration tests for new event names and stable old fields.
- Modify `tests/test_opencode_agent_config.py` and `tests/test_codeagent_rbac.py`: assert MCP infrastructure tools are visible in profile and RBAC policy validation.

---

### Task 1: Add Planner and Executor Contracts

**Files:**
- Create: `app/services/codeagent_plan_executor.py`
- Create: `tests/test_codeagent_plan_executor.py`

**Interfaces:**
- Consumes: `IntentResult` from `app.services.codeagent_intent.classify_codeagent_intent`.
- Produces:
  - `create_initial_plan(intent_result: IntentResult, agent_name: str) -> list[PlanStep]`
  - `current_plan_step(state: Mapping[str, object]) -> PlanStep | None`
  - `append_executor_report(state: Mapping[str, object], report: ExecutorReport) -> dict[str, object]`
  - `evaluate_planner_decision(state: Mapping[str, object]) -> PlannerDecision`

- [ ] **Step 1: Write the failing contract tests**

Add `tests/test_codeagent_plan_executor.py`:

```python
from app.services.codeagent_intent import classify_codeagent_intent
from app.services.codeagent_plan_executor import (
    append_executor_report,
    create_initial_plan,
    current_plan_step,
    evaluate_planner_decision,
)


def test_create_initial_plan_for_debug_query_has_evidence_code_and_runtime_steps() -> None:
    intent = classify_codeagent_intent("接口 /api/v1/code-agent/tasks 报错 422，帮我排查")

    plan = create_initial_plan(intent, "general")

    assert [step["id"] for step in plan] == ["step-1", "step-2", "step-3"]
    assert plan[0]["title"] == "Collect evidence"
    assert "deepresearch_retrieval" in plan[0]["allowed_tools"]
    assert "code_symbol_search" in plan[1]["allowed_tools"]
    assert "error_code_query" in plan[2]["allowed_tools"]
    assert all(step["status"] == "pending" for step in plan)


def test_current_plan_step_returns_first_pending_step() -> None:
    intent = classify_codeagent_intent("解释 CodeAgentState 怎么工作")
    plan = create_initial_plan(intent, "general")
    state = {"plan": [{**plan[0], "status": "completed"}, *plan[1:]], "current_step_index": 0}

    step = current_plan_step(state)

    assert step is not None
    assert step["id"] == "step-2"


def test_append_executor_report_marks_step_completed() -> None:
    intent = classify_codeagent_intent("解释 CodeAgentState 怎么工作")
    plan = create_initial_plan(intent, "general")

    update = append_executor_report(
        {"plan": plan, "executor_reports": []},
        {"step_id": "step-1", "status": "success", "summary": "ok", "observations": [], "evidence": [], "gaps": [], "conflicts": [], "retrieval_quality": None, "tool_results": [], "confidence": 0.8, "react_trace": []},
    )

    assert update["plan"][0]["status"] == "completed"
    assert update["executor_reports"][0]["step_id"] == "step-1"


def test_planner_decision_blocks_on_insufficient_retrieval() -> None:
    decision = evaluate_planner_decision(
        {
            "plan": [{"id": "step-1", "status": "blocked"}],
            "executor_reports": [
                {
                    "step_id": "step-1",
                    "status": "blocked",
                    "summary": "retrieval blocked",
                    "retrieval_quality": {"status": "insufficient"},
                    "gaps": ["no citations"],
                    "observations": [],
                    "evidence": [],
                    "conflicts": [],
                    "tool_results": [],
                    "confidence": 0.0,
                    "react_trace": [],
                }
            ],
        }
    )

    assert decision["action"] == "block_due_to_missing_evidence"
```

- [ ] **Step 2: Run the new test to verify it fails**

Run: `python -m pytest tests/test_codeagent_plan_executor.py -q`

Expected: FAIL with `ModuleNotFoundError: No module named 'app.services.codeagent_plan_executor'`.

- [ ] **Step 3: Add the minimal contract implementation**

Create `app/services/codeagent_plan_executor.py`:

```python
from __future__ import annotations

from typing import Callable, Literal, Mapping, TypedDict

from app.services.codeagent_intent import IntentResult


PlanStepStatus = Literal["pending", "running", "completed", "blocked", "human_confirm_required"]
ExecutorStatus = Literal["success", "blocked", "failed", "max_iterations_reached", "permission_denied", "human_confirm_required"]
PlannerAction = Literal[
    "continue_next_step",
    "revise_plan",
    "finish_with_answer",
    "block_due_to_missing_evidence",
    "human_confirm_required",
]


class PlanStep(TypedDict):
    id: str
    title: str
    objective: str
    allowed_tools: list[str]
    success_criteria: list[str]
    expected_observations: list[str]
    risk_level: str
    max_iterations: int
    status: PlanStepStatus


class ReActTraceItem(TypedDict):
    iteration: int
    thought_summary: str
    action: dict[str, object]
    observation: dict[str, object]
    timestamp: str
    duration_ms: int


class ExecutorReport(TypedDict):
    step_id: str
    status: ExecutorStatus
    summary: str
    observations: list[dict[str, object]]
    evidence: list[dict[str, object]]
    gaps: list[str]
    conflicts: list[dict[str, object]]
    retrieval_quality: dict[str, object] | None
    tool_results: list[dict[str, object]]
    confidence: float
    react_trace: list[ReActTraceItem]


class PlannerDecision(TypedDict):
    action: PlannerAction
    reason: str
    next_step_id: str | None
    revised_plan: list[PlanStep] | None


def create_initial_plan(intent_result: IntentResult, agent_name: str) -> list[PlanStep]:
    steps: list[PlanStep] = [
        {
            "id": "step-1",
            "title": "Collect evidence",
            "objective": "Retrieve project and documentation evidence relevant to the user goal.",
            "allowed_tools": ["deepresearch_retrieval", "search_knowledge_base", "knowledge_search", "api_doc_search"],
            "success_criteria": ["retrieval_quality.status is sufficient"],
            "expected_observations": ["retrieved_context", "research_evidence", "retrieval_quality"],
            "risk_level": "low",
            "max_iterations": 3,
            "status": "pending",
        },
        {
            "id": "step-2",
            "title": "Inspect code path",
            "objective": "Find concrete routes, symbols, snippets, and call graph evidence.",
            "allowed_tools": ["code_symbol_search", "call_graph_query", "grep_search_pattern", "view_source_code"],
            "success_criteria": ["at least one cited code reference is found"],
            "expected_observations": ["code_refs", "source_snippets", "call_graph"],
            "risk_level": "low",
            "max_iterations": 4,
            "status": "pending",
        },
    ]
    runtime_tools = [tool for tool in intent_result.executable_tools if tool in {"log_query", "error_code_query", "readonly_sql_query", "ticket_query"}]
    if runtime_tools:
        steps.append(
            {
                "id": "step-3",
                "title": "Check runtime symptoms",
                "objective": "Inspect governed runtime, error, ticket, or SQL observations required by the intent.",
                "allowed_tools": runtime_tools,
                "success_criteria": ["runtime observation supports, blocks, or rules out the suspected symptom"],
                "expected_observations": ["tool_results"],
                "risk_level": intent_result.risk_level,
                "max_iterations": 2,
                "status": "pending",
            }
        )
    return steps


def current_plan_step(state: Mapping[str, object]) -> PlanStep | None:
    plan = list(state.get("plan") or [])
    cursor = int(state.get("current_step_index") or 0)
    for raw_step in plan[cursor:]:
        step = dict(raw_step)
        if step.get("status") in {"pending", "running"}:
            return step  # type: ignore[return-value]
    return None


def append_executor_report(state: Mapping[str, object], report: ExecutorReport) -> dict[str, object]:
    plan: list[PlanStep] = [dict(step) for step in list(state.get("plan") or [])]  # type: ignore[list-item]
    next_status: PlanStepStatus = "completed" if report["status"] == "success" else "blocked"
    if report["status"] == "human_confirm_required":
        next_status = "human_confirm_required"
    for index, step in enumerate(plan):
        if step["id"] == report["step_id"]:
            plan[index] = {**step, "status": next_status}
            break
    return {
        "plan": plan,
        "executor_reports": list(state.get("executor_reports") or []) + [report],
    }


def evaluate_planner_decision(state: Mapping[str, object]) -> PlannerDecision:
    reports = list(state.get("executor_reports") or [])
    latest = dict(reports[-1]) if reports else {}
    if latest.get("status") == "human_confirm_required":
        return {"action": "human_confirm_required", "reason": "Executor stopped for human confirmation.", "next_step_id": None, "revised_plan": None}
    if latest.get("status") in {"permission_denied", "blocked"}:
        quality = latest.get("retrieval_quality") if isinstance(latest.get("retrieval_quality"), dict) else {}
        if quality.get("status") == "insufficient":
            return {"action": "block_due_to_missing_evidence", "reason": "DeepResearch evidence quality is insufficient.", "next_step_id": None, "revised_plan": None}
    next_step = current_plan_step(state)
    if next_step:
        return {"action": "continue_next_step", "reason": f"Continue with {next_step['id']}.", "next_step_id": next_step["id"], "revised_plan": None}
    return {"action": "finish_with_answer", "reason": "All plan steps are complete.", "next_step_id": None, "revised_plan": None}
```

- [ ] **Step 4: Run the contract tests**

Run: `python -m pytest tests/test_codeagent_plan_executor.py -q`

Expected: PASS.

- [ ] **Step 5: Commit only Task 1 files**

```bash
git add app/services/codeagent_plan_executor.py tests/test_codeagent_plan_executor.py
git commit -m "feat: add plan executor contracts"
```

---

### Task 2: Add Governed Tool Gateway for ReAct Actions

**Files:**
- Modify: `app/services/codeagent_plan_executor.py`
- Modify: `app/services/codeagent_rbac.py`
- Modify: `app/services/opencode_agent_config.py`
- Modify: `opencode.json`
- Modify: `config/rbac_policy.json`
- Modify: `tests/test_codeagent_plan_executor.py`
- Modify: `tests/test_opencode_agent_config.py`

**Interfaces:**
- Consumes: `resolve_role_tool_access(policy, role, agent, tool_name)` and `call_codeagent_mcp_tool(tool_name, payload)`.
- Produces:
  - `execute_react_action(state: Mapping[str, object], action: Mapping[str, object], tool_caller: Callable[[str, dict[str, object]], object]) -> dict[str, object]`

- [ ] **Step 1: Write failing gateway tests**

Append to `tests/test_codeagent_plan_executor.py`:

```python
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_plan_executor import execute_react_action


def test_execute_react_action_calls_mcp_client_and_normalizes_observation() -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_tool_caller(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        calls.append((tool_name, payload))
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={"status": "success", "summary": "evidence found", "data": {"value": 1}},
        )

    observation = execute_react_action(
        {"agent_name": "general", "user_role": "admin"},
        {"tool": "search_knowledge_base", "args": {"query": "422"}},
        fake_tool_caller,
    )

    assert calls == [("search_knowledge_base", {"query": "422"})]
    assert observation["tool_name"] == "search_knowledge_base"
    assert observation["status"] == "success"
    assert observation["permission_action"] == "allow"
    assert observation["requires_human_confirm"] is False


def test_execute_react_action_stops_for_human_confirmation() -> None:
    def forbidden_tool_caller(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        raise AssertionError("ask tools must stop before execution")

    observation = execute_react_action(
        {"agent_name": "general", "user_role": "admin"},
        {"tool": "readonly_sql_query", "args": {"sql": "select id from user_accounts", "max_rows": 10}},
        forbidden_tool_caller,
    )

    assert observation["tool_name"] == "readonly_sql_query"
    assert observation["status"] == "requires_human_confirm"
    assert observation["permission_action"] == "ask"
    assert observation["requires_human_confirm"] is True


def test_reviewer_agent_denies_runtime_react_action() -> None:
    def forbidden_tool_caller(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        raise AssertionError("deny tools must stop before execution")

    observation = execute_react_action(
        {"agent_name": "reviewer", "user_role": "admin"},
        {"tool": "log_query", "args": {"keyword": "422", "limit": 5}},
        forbidden_tool_caller,
    )

    assert observation["status"] == "permission_denied"
    assert observation["permission_action"] == "deny"
```

- [ ] **Step 2: Run gateway tests to verify they fail**

Run: `python -m pytest tests/test_codeagent_plan_executor.py -q`

Expected: FAIL with `ImportError` or `AttributeError` for `execute_react_action`.

- [ ] **Step 3: Make MCP infrastructure tools visible to RBAC**

In `app/services/codeagent_rbac.py`, update `TOOL_DOMAINS`:

```python
TOOL_DOMAINS: dict[str, str] = {
    "search_knowledge_base": "code_docs",
    "deepresearch_retrieval": "code_docs",
    "grep_search_pattern": "code_docs",
    "view_source_code": "code_docs",
    "fetch_latest_logs": "runtime",
    "search_code": "code_docs",
    "api_doc_search": "code_docs",
    "code_symbol_search": "code_docs",
    "call_graph_query": "code_docs",
    "knowledge_search": "code_docs",
    "coding_standard_search": "code_docs",
    "error_code_query": "code_docs",
    "log_query": "runtime",
    "ticket_query": "runtime",
    "table_schema_search": "database",
    "readonly_sql_query": "database",
    "agent_tool_audit_logs": "audit",
    "task_events": "audit",
    "metrics": "audit",
    "retrieval_cache_clear": "admin",
}
```

Replace `_configured_tool_names()` with:

```python
def _configured_tool_names() -> set[str]:
    from app.services.codeagent_mcp_tools import list_mcp_tools

    return {tool.name for tool in list_mcp_tools()}
```

In `app/services/opencode_agent_config.py`, add these tools to `DEFAULT_PROJECT_CONFIG["agents"]`:

```python
"search_knowledge_base": "allow",
"deepresearch_retrieval": "allow",
"grep_search_pattern": "allow",
"view_source_code": "allow",
"fetch_latest_logs": "ask",
```

Add the same keys to `opencode.json` for `general` and `debugger`; add only the read-only evidence/code tools to `reviewer`; add `search_knowledge_base`, `deepresearch_retrieval`, and `knowledge_search` to `sql_analyst`.

In `config/rbac_policy.json`, add:

```json
"search_knowledge_base": "allow",
"deepresearch_retrieval": "allow",
"grep_search_pattern": "allow",
"view_source_code": "allow",
"fetch_latest_logs": "ask"
```

Use the same safety pattern as existing roles: `user`, `developer`, `operator`, `auditor`, and `admin` can use evidence/code read tools; runtime log fetch remains `ask` for `developer`, `operator`, and `admin`; `reviewer` keeps runtime tools denied.

- [ ] **Step 4: Implement the gateway functions**

Append to `app/services/codeagent_plan_executor.py`:

```python
import time
from datetime import datetime, timezone

from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_rbac import load_rbac_policy, resolve_role_tool_access
from app.services.opencode_agent_config import get_agent_profile


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def execute_react_action(
    state: Mapping[str, object],
    action: Mapping[str, object],
    tool_caller: Callable[[str, dict[str, object]], MCPToolResult],
) -> dict[str, object]:
    tool_name = str(action.get("tool") or "")
    payload = dict(action.get("args") or action.get("payload") or {})
    started_at = time.perf_counter()
    agent = get_agent_profile(str(state.get("agent_name") or "general"))
    permission = resolve_role_tool_access(
        load_rbac_policy(),
        str(state.get("user_role") or "admin"),
        agent,
        tool_name,
    )
    if permission.action == "deny":
        return _blocked_observation(tool_name, payload, permission, started_at, "permission_denied")
    if permission.requires_human_confirm or tool_name == "readonly_sql_query":
        return _blocked_observation(tool_name, payload, permission, started_at, "requires_human_confirm")

    result = tool_caller(tool_name, payload)
    duration_ms = int((time.perf_counter() - started_at) * 1000)
    return {
        "tool_name": result.tool_name,
        "payload": result.payload,
        "status": result.status,
        "result": result.result,
        "duration_ms": duration_ms,
        "timestamp": utc_timestamp(),
        "permission_action": permission.action,
        "permission_reason": permission.reason,
        "requires_human_confirm": permission.requires_human_confirm,
        "risk_level": "medium" if permission.domain in {"runtime", "database"} else "low",
    }


def _blocked_observation(tool_name: str, payload: dict[str, object], permission: object, started_at: float, status: str) -> dict[str, object]:
    duration_ms = int((time.perf_counter() - started_at) * 1000)
    return {
        "tool_name": tool_name,
        "payload": payload,
        "status": status,
        "result": {"status": status, "summary": getattr(permission, "reason", "")},
        "duration_ms": duration_ms,
        "timestamp": utc_timestamp(),
        "permission_action": getattr(permission, "action", "deny"),
        "permission_reason": getattr(permission, "reason", ""),
        "requires_human_confirm": bool(getattr(permission, "requires_human_confirm", False)),
        "risk_level": "medium",
    }
```

- [ ] **Step 5: Update config tests for infrastructure tools**

In `tests/test_opencode_agent_config.py`, add assertions:

```python
def test_default_profiles_include_mcp_infrastructure_tools() -> None:
    config = load_opencode_project_config()
    general_tools = config["agents"]["general"]["tools"]

    assert general_tools["search_knowledge_base"] == "allow"
    assert general_tools["deepresearch_retrieval"] == "allow"
    assert general_tools["grep_search_pattern"] == "allow"
    assert general_tools["view_source_code"] == "allow"
    assert general_tools["fetch_latest_logs"] == "ask"
```

- [ ] **Step 6: Run focused gateway and config tests**

Run: `python -m pytest tests/test_codeagent_plan_executor.py tests/test_opencode_agent_config.py tests/test_codeagent_rbac.py -q`

Expected: PASS.

- [ ] **Step 7: Commit only Task 2 files**

```bash
git add app/services/codeagent_plan_executor.py app/services/codeagent_rbac.py app/services/opencode_agent_config.py opencode.json config/rbac_policy.json tests/test_codeagent_plan_executor.py tests/test_opencode_agent_config.py
git commit -m "feat: govern react tool actions"
```

---

### Task 3: Implement Executor ReAct Loop

**Files:**
- Modify: `app/services/codeagent_plan_executor.py`
- Modify: `tests/test_codeagent_plan_executor.py`

**Interfaces:**
- Consumes: `execute_react_action(state: Mapping[str, object], action: Mapping[str, object], tool_caller: Callable[[str, dict[str, object]], MCPToolResult]) -> dict[str, object]`.
- Produces:
  - `choose_react_action(step: PlanStep, observations: list[dict[str, object]], query: str, intent_entities: Mapping[str, str], retrieval_scopes: list[str]) -> dict[str, object]`
  - `build_executor_report(step: PlanStep, observations: list[dict[str, object]], trace: list[ReActTraceItem]) -> ExecutorReport`
  - `executor_react_step(state: Mapping[str, object], tool_caller: Callable[[str, dict[str, object]], MCPToolResult]) -> dict[str, object]`

- [ ] **Step 1: Write failing Executor tests**

Append to `tests/test_codeagent_plan_executor.py`:

```python
from app.services.codeagent_plan_executor import executor_react_step


def test_executor_react_step_collects_deepresearch_evidence() -> None:
    intent = classify_codeagent_intent("SSE progress events reviewer writer evidence")
    plan = create_initial_plan(intent, "general")

    def fake_tool_caller(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        assert tool_name == "deepresearch_retrieval"
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={
                "retrieved_context": [{"citation": "docs/codeagent-architecture.md:30", "title": "workflow"}],
                "research_evidence": [{"citation": "docs/codeagent-architecture.md:30"}],
                "research_rounds": 1,
                "evidence_score": 0.8,
                "gaps": [],
                "conflicts": [],
                "retrieval_quality": {"status": "sufficient", "evidence_count": 1, "citation_count": 1, "average_confidence": 0.8},
            },
        )

    update = executor_react_step(
        {
            "user_query": "SSE progress events reviewer writer evidence",
            "agent_name": "general",
            "user_role": "admin",
            "plan": plan,
            "current_step_index": 0,
            "executor_reports": [],
            "intent": intent.intent,
            "normalized_query": intent.normalized_query,
            "retrieval_scopes": intent.retrieval_scopes,
            "task_plan": ["collect evidence"],
        },
        fake_tool_caller,
    )

    report = update["executor_reports"][0]
    assert report["status"] == "success"
    assert report["react_trace"][0]["action"]["tool"] == "deepresearch_retrieval"
    assert update["retrieval_quality"]["status"] == "sufficient"


def test_executor_react_step_stops_when_evidence_is_insufficient() -> None:
    intent = classify_codeagent_intent("xqzvnotfoundtoken")
    plan = create_initial_plan(intent, "general")

    def fake_tool_caller(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        return MCPToolResult(
            tool_name=tool_name,
            payload=payload,
            status="success",
            result={
                "retrieved_context": [],
                "research_evidence": [],
                "research_rounds": 3,
                "evidence_score": 0.0,
                "gaps": ["no evidence"],
                "conflicts": [],
                "retrieval_quality": {"status": "insufficient", "evidence_count": 0, "citation_count": 0, "average_confidence": 0.0},
            },
        )

    update = executor_react_step(
        {
            "user_query": "xqzvnotfoundtoken",
            "agent_name": "general",
            "user_role": "admin",
            "plan": plan,
            "current_step_index": 0,
            "executor_reports": [],
            "intent": intent.intent,
            "normalized_query": intent.normalized_query,
            "retrieval_scopes": intent.retrieval_scopes,
            "task_plan": ["collect evidence"],
        },
        fake_tool_caller,
    )

    assert update["executor_reports"][0]["status"] == "blocked"
    assert update["workflow_status"] == "executor_reported"
    assert update["gaps"] == ["no evidence"]


def test_executor_react_step_returns_human_confirm_required_for_sql() -> None:
    intent = classify_codeagent_intent("select id username from user_accounts readonly sql")
    plan = create_initial_plan(intent, "general")
    state = {
        "user_query": "select id username from user_accounts readonly sql",
        "agent_name": "general",
        "user_role": "admin",
        "plan": [{**plan[-1], "id": "step-3"}],
        "current_step_index": 0,
        "executor_reports": [],
    }

    def forbidden_tool_caller(tool_name: str, payload: dict[str, object]) -> MCPToolResult:
        raise AssertionError("SQL should stop for confirmation")

    update = executor_react_step(state, forbidden_tool_caller)

    assert update["executor_reports"][0]["status"] == "human_confirm_required"
    assert update["tool_results"][0]["tool"] == "readonly_sql_query"
```

- [ ] **Step 2: Run Executor tests to verify they fail**

Run: `python -m pytest tests/test_codeagent_plan_executor.py -q`

Expected: FAIL with missing `executor_react_step`.

- [ ] **Step 3: Add action selection and report aggregation**

Append to `app/services/codeagent_plan_executor.py`:

```python
from app.services.codeagent_intent import classify_codeagent_intent


def choose_react_action(
    step: PlanStep,
    observations: list[dict[str, object]],
    query: str,
    intent_entities: Mapping[str, str],
    retrieval_scopes: list[str],
) -> dict[str, object]:
    used_tools = {str(item.get("tool_name")) for item in observations}
    allowed_tools = set(step["allowed_tools"])
    if "deepresearch_retrieval" in allowed_tools and "deepresearch_retrieval" not in used_tools:
        return {
            "tool": "deepresearch_retrieval",
            "args": {
                "user_query": query,
                "retrieval_scopes": retrieval_scopes,
                "task_plan": [step["objective"]],
            },
        }
    if "code_symbol_search" in allowed_tools and "code_symbol_search" not in used_tools:
        return {"tool": "code_symbol_search", "args": {"query": query, "top_k": 6}}
    if "call_graph_query" in allowed_tools and "code_symbol_search" in used_tools and "call_graph_query" not in used_tools:
        return {"tool": "call_graph_query", "args": {"query": query, "top_k": 2, "max_related": 8}}
    if "error_code_query" in allowed_tools and "error_code_query" not in used_tools:
        return {"tool": "error_code_query", "args": {"error_code": str(intent_entities.get("status_code") or "422")}}
    if "log_query" in allowed_tools and "log_query" not in used_tools:
        return {"tool": "log_query", "args": {"trace_id": intent_entities.get("trace_id"), "keyword": query, "api_path": intent_entities.get("api_path"), "limit": 5}}
    if "readonly_sql_query" in allowed_tools and "readonly_sql_query" not in used_tools:
        return {"tool": "readonly_sql_query", "args": {"sql": query, "max_rows": 100, "human_confirmed": False}}
    return {"type": "finish", "reason": "No remaining useful action for this step."}


def thought_summary_for(step: PlanStep, observations: list[dict[str, object]]) -> str:
    if not observations:
        return f"Need first observation for {step['id']}: {step['objective']}"
    latest = observations[-1]
    return f"Latest observation from {latest.get('tool_name')} has status {latest.get('status')}; check success criteria for {step['id']}."


def step_success(step: PlanStep, observations: list[dict[str, object]]) -> bool:
    if not observations:
        return False
    latest = observations[-1]
    result = latest.get("result") if isinstance(latest.get("result"), dict) else {}
    if step["id"] == "step-1":
        quality = result.get("retrieval_quality") if isinstance(result, dict) else {}
        return isinstance(quality, dict) and quality.get("status") == "sufficient"
    if step["id"] == "step-2":
        return any(item.get("status") == "success" for item in observations)
    if step["id"] == "step-3":
        return any(item.get("status") in {"success", "requires_human_confirm", "permission_denied"} for item in observations)
    return latest.get("status") == "success"
```

- [ ] **Step 4: Add `executor_react_step` and report builder**

Append to `app/services/codeagent_plan_executor.py`:

```python
def executor_react_step(
    state: Mapping[str, object],
    tool_caller: Callable[[str, dict[str, object]], MCPToolResult],
) -> dict[str, object]:
    step = current_plan_step(state)
    if step is None:
        return {"workflow_status": "no_plan_step"}
    query = str(state.get("user_query") or "")
    entities = classify_codeagent_intent(query).entities
    retrieval_scopes = [str(item) for item in list(state.get("retrieval_scopes") or [])]
    observations: list[dict[str, object]] = []
    trace: list[ReActTraceItem] = []

    for iteration in range(1, int(step["max_iterations"]) + 1):
        thought = thought_summary_for(step, observations)
        action = choose_react_action(step, observations, query, entities, retrieval_scopes)
        if action.get("type") == "finish":
            break
        observation = execute_react_action(state, action, tool_caller)
        observations.append(observation)
        trace.append(
            {
                "iteration": iteration,
                "thought_summary": thought,
                "action": dict(action),
                "observation": observation,
                "timestamp": str(observation.get("timestamp") or utc_timestamp()),
                "duration_ms": int(observation.get("duration_ms") or 0),
            }
        )
        if observation["status"] == "permission_denied":
            report = build_executor_report(step, observations, trace, "permission_denied")
            return _executor_update(state, report)
        if observation["status"] == "requires_human_confirm":
            report = build_executor_report(step, observations, trace, "human_confirm_required")
            return _executor_update(state, report)
        if step["id"] == "step-1":
            quality = dict(observation.get("result", {}).get("retrieval_quality", {})) if isinstance(observation.get("result"), dict) else {}
            if quality.get("status") == "insufficient":
                report = build_executor_report(step, observations, trace, "blocked")
                return _executor_update(state, report)
        if step_success(step, observations):
            report = build_executor_report(step, observations, trace, "success")
            return _executor_update(state, report)

    report = build_executor_report(step, observations, trace, "max_iterations_reached")
    return _executor_update(state, report)


def build_executor_report(
    step: PlanStep,
    observations: list[dict[str, object]],
    trace: list[ReActTraceItem],
    status: ExecutorStatus,
) -> ExecutorReport:
    latest_result = observations[-1].get("result", {}) if observations else {}
    result = latest_result if isinstance(latest_result, dict) else {}
    return {
        "step_id": step["id"],
        "status": status,
        "summary": str(result.get("summary") or f"{step['title']} finished with {status}."),
        "observations": observations,
        "evidence": list(result.get("research_evidence", [])) if isinstance(result.get("research_evidence"), list) else [],
        "gaps": list(result.get("gaps", [])) if isinstance(result.get("gaps"), list) else [],
        "conflicts": list(result.get("conflicts", [])) if isinstance(result.get("conflicts"), list) else [],
        "retrieval_quality": dict(result.get("retrieval_quality", {})) if isinstance(result.get("retrieval_quality"), dict) else None,
        "tool_results": [
            _tool_result_from_observation(item)
            for item in observations
            if item.get("tool_name") in {"log_query", "error_code_query", "readonly_sql_query", "ticket_query"}
        ],
        "confidence": 0.8 if status == "success" else 0.3,
        "react_trace": trace,
    }


def _tool_result_from_observation(observation: Mapping[str, object]) -> dict[str, object]:
    return {
        "tool": observation.get("tool_name"),
        "status": observation.get("status"),
        "risk_level": observation.get("risk_level"),
        "permission_action": observation.get("permission_action"),
        "permission_reason": observation.get("permission_reason"),
        "requires_human_confirm": observation.get("requires_human_confirm"),
        "payload": observation.get("payload", {}),
        "duration_ms": observation.get("duration_ms", 0),
        "result": observation.get("result"),
    }


def _executor_update(state: Mapping[str, object], report: ExecutorReport) -> dict[str, object]:
    update = append_executor_report(state, report)
    for observation in report["observations"]:
        _merge_observation_fields(update, observation)
    update["react_trace"] = list(state.get("react_trace") or []) + report["react_trace"]
    update["tool_results"] = list(state.get("tool_results") or []) + report["tool_results"]
    update["mcp_tool_calls"] = list(state.get("mcp_tool_calls") or []) + [_mcp_trace_from_observation(item) for item in report["observations"]]
    update["workflow_status"] = "executor_reported"
    return update


def _merge_observation_fields(update: dict[str, object], observation: Mapping[str, object]) -> None:
    result = observation.get("result") if isinstance(observation.get("result"), dict) else {}
    if "retrieved_context" in result:
        update["retrieved_context"] = list(result.get("retrieved_context") or [])
        update["research_evidence"] = list(result.get("research_evidence") or [])
        update["research_rounds"] = int(result.get("research_rounds") or 1)
        update["evidence_score"] = float(result.get("evidence_score") or 0.0)
        update["gaps"] = list(result.get("gaps") or [])
        update["conflicts"] = list(result.get("conflicts") or [])
        update["retrieval_quality"] = dict(result.get("retrieval_quality") or {})


def _mcp_trace_from_observation(observation: Mapping[str, object]) -> dict[str, object]:
    return {
        "tool_name": observation.get("tool_name"),
        "payload": observation.get("payload", {}),
        "status": observation.get("status"),
        "result": observation.get("result", {}),
        "duration_ms": observation.get("duration_ms", 0),
        "timestamp": observation.get("timestamp"),
    }
```

- [ ] **Step 5: Run Executor unit tests**

Run: `python -m pytest tests/test_codeagent_plan_executor.py -q`

Expected: PASS.

- [ ] **Step 6: Commit only Task 3 files**

```bash
git add app/services/codeagent_plan_executor.py tests/test_codeagent_plan_executor.py
git commit -m "feat: add executor react loop"
```

---

### Task 4: Replace Workflow Graph with Planner and Executor

**Files:**
- Modify: `app/services/codeagent_workflow.py`
- Modify: `tests/test_codeagent_workflow.py`
- Modify: `tests/test_codeagent_mcp_service.py`

**Interfaces:**
- Consumes:
  - `create_initial_plan`
  - `evaluate_planner_decision`
  - `executor_react_step`
  - `call_codeagent_mcp_tool`
- Produces:
  - `planner_node(state: CodeAgentState) -> CodeAgentState`
  - `executor_react_node(state: CodeAgentState) -> CodeAgentState`
  - route function `_route_after_planner(state: CodeAgentState) -> str`

- [ ] **Step 1: Update workflow tests for new route and preserved fields**

Modify `tests/test_codeagent_workflow.py`:

```python
def test_workflow_returns_plan_executor_route_and_react_trace() -> None:
    result = run_codeagent_workflow("SSE progress events reviewer writer evidence", "interviewer")

    assert result["route_type"] == "plan_executor"
    assert result["plan"]
    assert result["executor_reports"]
    assert result["react_trace"]
    assert result["agents"] == ["planner", "executor"]
    assert result["retrieval_quality"]["status"] == "sufficient"


def test_general_knowledge_question_bypasses_retrieval_gate(monkeypatch) -> None:
    fake_client = _FakeQwenClient()
    monkeypatch.setattr(codeagent_workflow, "get_qwen_client", lambda: fake_client)

    result = run_codeagent_workflow("404not found是什么意思", "interviewer")

    assert result["status"] == "answer_generated"
    assert result["intent"] == "general_knowledge"
    assert result["route_type"] == "direct_llm"
    assert result["retrieval_quality"]["status"] == "not_required"
    assert result["mcp_tool_calls"] == []
    assert result["agents"] == ["planner", "direct_llm"]
```

Keep the old tests for `mcp_tool_calls`, `tool_results`, `retrieval_gate`, and direct answers, but change route expectation from `agent_workloop` to `plan_executor`.

- [ ] **Step 2: Run focused workflow tests to verify they fail**

Run: `python -m pytest tests/test_codeagent_workflow.py tests/test_codeagent_mcp_service.py -q`

Expected: FAIL on old route names, missing `executor_reports`, and missing `react_trace`.

- [ ] **Step 3: Import Planner/Executor helpers into workflow**

In `app/services/codeagent_workflow.py`, add imports:

```python
from app.services.codeagent_plan_executor import (
    append_executor_report,
    create_initial_plan,
    current_plan_step,
    evaluate_planner_decision,
    executor_react_step,
)
```

Extend `CodeAgentState`:

```python
    plan: list[dict[str, object]]
    current_step_index: int
    executor_reports: list[dict[str, object]]
    planner_decision: dict[str, object]
    react_trace: list[dict[str, object]]
```

- [ ] **Step 4: Replace planner and executor node logic**

Replace `_route_type_for_intent`:

```python
def _route_type_for_intent(intent: str) -> str:
    return "direct_llm" if intent == "general_knowledge" else "plan_executor"
```

Replace `planner_node`:

```python
def planner_node(state: CodeAgentState) -> CodeAgentState:
    query = state["user_query"]
    if not state.get("plan"):
        intent_result = classify_codeagent_intent(query)
        agent = get_agent_profile(state.get("agent_name"))
        if intent_result.intent == "general_knowledge":
            return {
                **intent_router_node(state),
                "route_type": "direct_llm",
                "workflow_status": "direct_answer_ready",
            }
        plan = create_initial_plan(intent_result, agent.name)
        return {
            "agent_name": agent.name,
            "agent": serialize_agent_profile(agent),
            "intent": intent_result.intent,
            "normalized_query": intent_result.normalized_query,
            "retrieval_scopes": intent_result.retrieval_scopes,
            "executable_tools": intent_result.executable_tools,
            "risk_level": intent_result.risk_level,
            "confidence": intent_result.confidence,
            "route_reason": intent_result.route_reason,
            "route_type": "plan_executor",
            "intent_reason": intent_result.reason,
            "human_review_required": intent_result.human_review_required,
            "tool_policies": intent_result.tool_policies,
            "task_plan": [step["objective"] for step in plan],
            "plan": plan,
            "current_step_index": 0,
            "executor_reports": [],
            "react_trace": [],
            "workflow_status": "plan_created",
        }

    decision = evaluate_planner_decision(state)
    if decision["action"] == "continue_next_step":
        next_step = current_plan_step(state)
        return {
            "planner_decision": decision,
            "current_step_index": _index_for_step(state.get("plan", []), next_step["id"]) if next_step else int(state.get("current_step_index", 0)),
            "workflow_status": "plan_step_ready",
        }
    if decision["action"] == "finish_with_answer":
        working_state: CodeAgentState = dict(state)
        working_state.update(reviewer_node(working_state))
        working_state.update(writer_node(working_state))
        return {
            **working_state,
            "planner_decision": decision,
            "workflow_status": "answer_generated",
        }
    return {"planner_decision": decision, "workflow_status": decision["action"]}
```

Add helper:

```python
def _index_for_step(plan: list[dict[str, object]], step_id: str) -> int:
    for index, step in enumerate(plan):
        if step.get("id") == step_id:
            return index
    return 0
```

Add node:

```python
def executor_react_node(state: CodeAgentState) -> CodeAgentState:
    return executor_react_step(state, call_codeagent_mcp_tool)  # type: ignore[return-value]
```

- [ ] **Step 5: Replace graph routing**

Replace `build_codeagent_graph()`:

```python
@lru_cache(maxsize=1)
def build_codeagent_graph():
    graph_builder = StateGraph(CodeAgentState)
    graph_builder.add_node("planner", _instrumented_node("planner", planner_node))
    graph_builder.add_node("direct_llm", _instrumented_node("direct_llm", direct_llm_node))
    graph_builder.add_node("executor_react", _instrumented_node("executor_react", executor_react_node))
    graph_builder.add_edge(START, "planner")
    graph_builder.add_conditional_edges(
        "planner",
        _route_after_planner,
        {
            "direct_llm": "direct_llm",
            "executor_react": "executor_react",
            "complete": END,
            "blocked": END,
            "human_confirm_required": END,
        },
    )
    graph_builder.add_edge("direct_llm", END)
    graph_builder.add_edge("executor_react", "planner")
    return graph_builder.compile()
```

Add route:

```python
def _route_after_planner(state: CodeAgentState) -> str:
    status = state.get("workflow_status")
    if status == "direct_answer_ready":
        return "direct_llm"
    if status in {"plan_created", "plan_step_ready", "plan_revised"}:
        return "executor_react"
    if status == "answer_generated":
        return "complete"
    if status == "human_confirm_required":
        return "human_confirm_required"
    return "blocked"
```

- [ ] **Step 6: Update final result payload**

In `run_codeagent_workflow()`, set agents and new fields:

```python
route_type = str(final_state.get("route_type") or "plan_executor")
agents = ["planner", "direct_llm"] if route_type == "direct_llm" else ["planner", "executor"]
payload = {
    "topic": topic,
    "requested_by": requested_by,
    "agent": final_state.get("agent", serialize_agent_profile(active_agent)),
    "status": final_state.get("workflow_status", "answer_generated"),
    "route_type": route_type,
    "plan": final_state.get("plan", final_state.get("task_plan", [])),
    "executor_reports": final_state.get("executor_reports", []),
    "react_trace": final_state.get("react_trace", []),
    "tool_results": final_state.get("tool_results", []),
    "mcp_tool_calls": final_state.get("mcp_tool_calls", []),
    "final_report": final_state.get("final_answer", ""),
    "retrieval_quality": final_state.get("retrieval_quality", {}),
    "agents": agents,
}
```

Keep existing keys: `task_plan`, `tool_results`, `mcp_tool_calls`, `review`, `final_report`, `research_evidence`, `retrieval_quality`, `agents`.

- [ ] **Step 7: Run workflow tests**

Run: `python -m pytest tests/test_codeagent_workflow.py tests/test_codeagent_mcp_service.py -q`

Expected: PASS.

- [ ] **Step 8: Commit only Task 4 files**

```bash
git add app/services/codeagent_workflow.py tests/test_codeagent_workflow.py tests/test_codeagent_mcp_service.py
git commit -m "feat: route workflow through planner executor graph"
```

---

### Task 5: Emit Plan/ReAct SSE Events and Preserve Console Compatibility

**Files:**
- Modify: `app/services/codeagent_workflow.py`
- Modify: `frontend/console/src/App.jsx`
- Modify: `tests/test_codeagent_workflow.py`
- Modify: `docs/codeagent-architecture.md`
- Modify: `README.md`

**Interfaces:**
- Consumes: `executor_reports`, `react_trace`, `plan`, `retrieval_quality`, and existing `_workflow_event()`.
- Produces: SSE events `plan_created`, `plan_step_started`, `react_thought_recorded`, `react_action_started`, `react_observation_received`, `executor_reported`, `plan_completed`, while retaining old-compatible events.

- [ ] **Step 1: Add failing stream event assertions**

Append to `tests/test_codeagent_workflow.py`:

```python
def test_plan_executor_stream_emits_plan_and_react_events() -> None:
    events = list(stream_codeagent_workflow_events("SSE progress events reviewer writer evidence", "interviewer"))
    event_names = [event["event"] for event in events]

    assert "plan_created" in event_names
    assert "plan_step_started" in event_names
    assert "react_thought_recorded" in event_names
    assert "react_action_started" in event_names
    assert "react_observation_received" in event_names
    assert "executor_reported" in event_names
    assert "plan_completed" in event_names
    assert "context_retrieved" in event_names
    assert "answer_generated" in event_names
    assert events[-1]["event"] == "completed"
```

- [ ] **Step 2: Run stream test to verify it fails**

Run: `python -m pytest tests/test_codeagent_workflow.py::test_plan_executor_stream_emits_plan_and_react_events -q`

Expected: FAIL because the new events are not emitted yet.

- [ ] **Step 3: Rewrite the plan-executor section in `stream_codeagent_workflow_events()`**

After `workflow_started`, call `planner_node(state)`, emit `plan_created`, then loop:

```python
state.update(planner_node(state))
if state.get("route_type") == "direct_llm":
    state.update(direct_llm_node(state))
    final_answer = state.get("final_answer", "")
    yield emit(
        "answer_generated",
        "answer",
        "General knowledge answer generated.",
        answer_preview=final_answer[:500],
        final_answer=final_answer,
    )
    yield emit(
        "completed",
        "workflow",
        "CodeAgent workflow completed.",
        result=_completed_result_payload(
            topic=topic,
            requested_by=requested_by,
            state=state,
            active_agent_payload=active_agent_payload,
        ),
    )
    return

yield emit(
    "plan_created",
    "planner",
    "Planner created the Plan-to-Executor task plan.",
    plan=state.get("plan", []),
    intent=state.get("intent"),
    route_type=state.get("route_type"),
)

while state.get("workflow_status") in {"plan_created", "plan_step_ready", "plan_revised"}:
    step = current_plan_step(state)
    if not step:
        break
    yield emit(
        "plan_step_started",
        "executor",
        f"Executor started plan step: {step.get('title')}.",
        step=step,
    )
    before_trace_count = len(state.get("react_trace", []))
    state.update(executor_react_node(state))
    new_trace = state.get("react_trace", [])[before_trace_count:]
    for trace in new_trace:
        yield emit("react_thought_recorded", "executor", "Executor recorded a Thought summary.", step_id=step.get("id"), thought_summary=trace.get("thought_summary"))
        yield emit("react_action_started", "executor", f"Executor selected action: {trace.get('action', {}).get('tool')}.", step_id=step.get("id"), action=trace.get("action"))
        observation = trace.get("observation", {})
        yield emit("react_observation_received", "executor", f"Executor received observation: {observation.get('tool_name')}.", step_id=step.get("id"), observation=observation)
        yield emit(
            "mcp_tool_call_completed",
            "mcp_tool_calling",
            f"MCP tool finished: {observation.get('tool_name')}.",
            tool=observation.get("tool_name"),
            status=observation.get("status"),
            payload=observation.get("payload", {}),
            result=observation.get("result", {}),
            trace=observation,
        )
    report = state.get("executor_reports", [{}])[-1]
    yield emit("executor_reported", "executor", f"Executor reported {report.get('status')} for {report.get('step_id')}.", report=report)
    state.update(planner_node(state))
```

Then emit `context_retrieved`, retrieval gate failure, `risk_reviewed`, `answer_generated`, and `completed` with the same payload shapes currently used.

- [ ] **Step 4: Preserve old event names**

When a trace action is about to execute, also emit:

```python
yield emit(
    "mcp_tool_call_started",
    "mcp_tool_calling",
    f"MCP tool planned or started: {trace.get('action', {}).get('tool')}.",
    tool=trace.get("action", {}).get("tool"),
    payload=trace.get("action", {}).get("args", {}),
)
```

When `state["tool_results"]` exists, keep emitting `tool_call_started` and `tool_call_completed` from existing code so the console and tests still recognize governed tool stages.

- [ ] **Step 5: Update console event classification**

In `frontend/console/src/App.jsx`, update `WORKFLOW_STEPS`:

```javascript
const WORKFLOW_STEPS = [
  { id: "planner", label: "planner", title: "规划任务计划" },
  { id: "executor", label: "executor", title: "ReAct 执行" },
  { id: "retrieval", label: "retrieval", title: "检索证据" },
  { id: "code_analyst", label: "code_analyst", title: "代码分析" },
  { id: "tool_executor", label: "tool_executor", title: "工具执行" },
  { id: "reviewer", label: "reviewer", title: "复核风险" },
  { id: "writer", label: "writer", title: "生成报告" },
];
```

Update `eventBelongsToStep`:

```javascript
if (stepId === "executor") {
  return name.includes("react") || name.includes("executor") || stage.includes("executor");
}
```

Keep the existing `tool_executor` branch so old `tool_call_*` and `mcp_tool_call_*` events remain visible.

- [ ] **Step 6: Update architecture docs**

In `docs/codeagent-architecture.md`, replace the old workflow list with:

```markdown
1. `planner`: classifies intent, creates ordered PlanSteps, evaluates ExecutorReports, and finalizes or blocks the task.
2. `executor`: executes the current PlanStep through a bounded ReAct loop: Thought summary, Action tool call, Observation result.
3. `tool_gateway`: keeps MCP execution, RBAC, human confirmation, audit and masking as the only path from Action to real tools.
4. `finalizer`: emits the cited engineering report only after Planner accepts the accumulated ExecutorReports.
```

In `README.md`, replace the main workflow bullet with:

```markdown
- LangGraph 主工作流：`planner -> executor_react -> planner`，Executor 内部对每个 PlanStep 执行 `Thought -> Action -> Observation`。
```

- [ ] **Step 7: Run backend and frontend-focused checks**

Run:

```bash
python -m pytest tests/test_codeagent_plan_executor.py tests/test_codeagent_workflow.py tests/test_codeagent_sse.py tests/test_codeagent_task_events.py tests/test_codeagent_rbac.py tests/test_codeagent_mcp_service.py -q
npm.cmd run build
```

Expected: pytest PASS; frontend build PASS.

- [ ] **Step 8: Commit only Task 5 files**

```bash
git add app/services/codeagent_workflow.py frontend/console/src/App.jsx tests/test_codeagent_workflow.py docs/codeagent-architecture.md README.md
git commit -m "feat: emit planner executor react events"
```

---

## Final Verification

- [ ] Run compile check:

```bash
python -m compileall app tests
```

Expected: no compile errors.

- [ ] Run focused regression suite:

```bash
python -m pytest tests/test_codeagent_plan_executor.py tests/test_codeagent_workflow.py tests/test_codeagent_intent.py tests/test_codeagent_sse.py tests/test_codeagent_task_events.py tests/test_codeagent_runtime_api.py tests/test_codeagent_rbac.py tests/test_codeagent_mcp_service.py tests/test_codeagent_mcp_tools.py -q
```

Expected: PASS.

- [ ] Run frontend build:

```bash
npm.cmd run build
```

Expected: build completes successfully.

- [ ] Inspect final git status:

```bash
git status --short
```

Expected: only pre-existing unrelated workspace changes remain, or a clean worktree if the implementer intentionally included them in the relevant task commits.
