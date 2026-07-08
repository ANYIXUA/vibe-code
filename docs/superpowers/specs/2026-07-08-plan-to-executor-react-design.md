# Plan-to-Executor ReAct Architecture Design

## Goal

把当前 CodeAgent 主工作流重构为清晰的双层架构：

- `Planner` 负责全局目标拆解、计划推进、阶段性复盘、重规划和最终回答。
- `Executor` 只执行 Planner 派发的当前单步任务，并在该任务内部运行严格的 ReAct 循环：`Thought -> Action -> Observation`。

本次设计保留现有产品外壳和运行边界，包括 `POST /api/v1/code-agent/tasks`、Redis Streams worker、PostgreSQL task/event/audit、SSE 回放、Agent Profile、RBAC、MCP 工具服务、DeepResearch evidence gate、代码索引、只读 SQL 风控和控制台入口。

## Current System

当前仓库已经从早期固定链路：

```text
planner -> retrieval -> code_analyst -> tool_executor -> reviewer -> writer
```

演进为更紧凑的 LangGraph：

```text
intent_router -> direct_llm
intent_router -> agent_core <-> execute_mcp_tool
```

其中 `agent_core` 已经具备 workloop 形态，但下一步工具选择仍主要来自规则函数，例如先 `search_knowledge_base`，再 `grep_search_pattern`，再 `view_source_code`，必要时 `fetch_latest_logs`。这不是完整的 ReAct：它缺少显式的单步目标、Thought 摘要、Action 决策协议、Observation 反馈和 ExecutorReport。

## Proposed Architecture

```text
User Goal
   |
   v
Planner
   | creates PlanStep[]
   | dispatches one current step
   v
Executor
   |
   +-- ReAct loop per step
       Thought summary -> Action tool call -> Observation real result
             ^---------------------------------------------|
   |
   v
ExecutorReport
   |
   v
Planner
   | continue / revise plan / finish / block / require confirmation
   v
Final Answer or Blocked Result
```

The external runtime remains unchanged:

```text
API -> PostgreSQL task -> Redis Streams -> Worker
Worker -> Planner/Executor LangGraph
Worker -> codeagent_task_events
Console -> /tasks/{task_id}/events/stream
Tools -> MCP gateway -> RBAC/audit/runtime services
```

## Design Choice

Use the medium refactor path:

- Keep the public API, persistence, queue, SSE, tool registry and MCP server stable.
- Replace the internal workflow roles with explicit Planner and Executor nodes.
- Move retrieval, code analysis and runtime tool calls behind Executor actions.
- Keep direct general-knowledge answers as a fast route outside the Executor, because they do not need project tools or evidence gates.

Rejected alternatives:

- Thin wrapper over the current graph: low risk, but it would keep the rule-driven pseudo-ReAct core.
- Multiple specialized executors: more flexible later, but too much surface area for the current product boundary.

## Planner Responsibilities

Planner owns the global task state.

It must:

- Classify intent and route type.
- Create ordered `PlanStep` records.
- Dispatch exactly one step to Executor at a time.
- Evaluate each `ExecutorReport`.
- Decide whether to continue, revise the remaining plan, finish, block on evidence quality, or require human confirmation.
- Generate the final answer from accumulated reports and citations.

It must not:

- Call repository, log, SQL or runtime tools directly.
- Fabricate evidence.
- Treat failed tool output as a successful observation.
- Bypass RBAC, `tenant_id`, `permission_tags` or audit boundaries.

Planner state:

```python
class PlannerState(TypedDict, total=False):
    user_query: str
    requested_by: str
    user_role: str
    agent_name: str
    route_type: str
    intent: str
    plan: list[PlanStep]
    current_step_index: int
    executor_reports: list[ExecutorReport]
    planner_decision: PlannerDecision
    retrieval_quality: dict[str, object]
    final_answer: str
    workflow_status: str
```

Plan step contract:

```python
class PlanStep(TypedDict):
    id: str
    title: str
    objective: str
    allowed_tools: list[str]
    success_criteria: list[str]
    expected_observations: list[str]
    risk_level: str
    max_iterations: int
    status: Literal["pending", "running", "completed", "blocked", "human_confirm_required"]
```

Planner decision contract:

```python
class PlannerDecision(TypedDict):
    action: Literal[
        "continue_next_step",
        "revise_plan",
        "finish_with_answer",
        "block_due_to_missing_evidence",
        "human_confirm_required",
    ]
    reason: str
    next_step_id: str | None
    revised_plan: list[PlanStep] | None
```

## Planner Prompt Template

```text
You are CodeAgent Planner.

Input:
- user_goal
- current_plan
- current_step_index
- executor_reports
- agent_profile
- user_role
- route_type
- intent

Rules:
1. Create or update a high-level ordered plan.
2. Each step must be executable by a tool-using Executor in isolation.
3. Dispatch only one current step.
4. After every ExecutorReport, choose exactly one decision:
   continue_next_step, revise_plan, finish_with_answer,
   block_due_to_missing_evidence, human_confirm_required.
5. Do not call tools directly.
6. If evidence quality is insufficient and no useful replan remains, block.
7. Preserve RBAC, tenant_id, permission_tags, audit and SSE visibility.
8. Final answers must cite accumulated observations; missing evidence must be disclosed.

Output JSON:
{
  "plan": [...],
  "decision": {...},
  "final_answer_draft": null | "..."
}
```

## Planner Pseudocode

```python
def planner_node(state: PlannerState) -> PlannerState:
    if not state.get("plan"):
        intent = classify_codeagent_intent(state["user_query"])
        if intent.intent == "general_knowledge":
            return {"route_type": "direct_llm", "workflow_status": "direct_answer_ready"}
        return {
            "route_type": "plan_executor",
            "intent": intent.intent,
            "plan": create_initial_plan(intent, state),
            "current_step_index": 0,
            "workflow_status": "plan_created",
        }

    decision = evaluate_executor_reports(state)
    if decision["action"] == "continue_next_step":
        return {
            "planner_decision": decision,
            "current_step_index": int(state["current_step_index"]) + 1,
            "workflow_status": "plan_step_ready",
        }
    if decision["action"] == "revise_plan":
        return {
            "planner_decision": decision,
            "plan": decision["revised_plan"],
            "workflow_status": "plan_revised",
        }
    if decision["action"] == "finish_with_answer":
        return {
            "planner_decision": decision,
            "final_answer": generate_final_answer(state),
            "workflow_status": "answer_generated",
        }
    return {
        "planner_decision": decision,
        "workflow_status": decision["action"],
    }
```

## Executor Responsibilities

Executor owns only the current PlanStep.

It must:

- Run a bounded ReAct loop for one step.
- Produce a compact Thought summary for internal trace and debug visibility.
- Emit exactly one Action per loop iteration.
- Execute actions only through the tool gateway.
- Treat tool return values as Observations.
- Stop with an `ExecutorReport`.

It must not:

- Rewrite the whole plan.
- Decide final user-facing answer.
- Skip permission checks.
- Assume a tool succeeded when the status is `failed`, `blocked` or `requires_human_confirm`.

Executor state:

```python
class ExecutorState(TypedDict, total=False):
    plan_step: PlanStep
    observations: list[dict[str, object]]
    react_trace: list[ReActTraceItem]
    executor_status: str
    executor_report: ExecutorReport
```

Trace contract:

```python
class ReActTraceItem(TypedDict):
    iteration: int
    thought_summary: str
    action: dict[str, object]
    observation: dict[str, object]
    timestamp: str
    duration_ms: int
```

Executor report:

```python
class ExecutorReport(TypedDict):
    step_id: str
    status: Literal[
        "success",
        "blocked",
        "failed",
        "max_iterations_reached",
        "permission_denied",
        "human_confirm_required",
    ]
    summary: str
    observations: list[dict[str, object]]
    evidence: list[dict[str, object]]
    gaps: list[str]
    conflicts: list[dict[str, object]]
    retrieval_quality: dict[str, object] | None
    tool_results: list[dict[str, object]]
    confidence: float
```

## Executor ReAct Prompt Template

```text
You are CodeAgent Executor.

You only solve the current PlanStep.
Do not solve the entire user goal.
Do not rewrite the global plan.

Current PlanStep:
{plan_step}

Available tools:
{allowed_tool_schemas}

Prior observations:
{observations}

Loop format:
Thought: brief internal summary of what is known, what is missing, and why the next action is needed.
Action: one JSON tool call, or {"type": "finish", "reason": "..."}.
Observation: real tool result injected by the runtime.

Rules:
1. Choose one action per iteration.
2. Use only allowed tools.
3. Tool args must match schema.
4. Stop when success criteria are met.
5. Stop if permission is denied, human confirmation is required, evidence gate blocks, or max iterations is reached.
6. Never invent observations.
7. Never expose secrets or raw credentials.
```

## Executor Pseudocode

```python
def executor_react_node(state: PlannerState) -> PlannerState:
    step = current_plan_step(state)
    executor = ExecutorState(plan_step=step, observations=[], react_trace=[])

    for iteration in range(step["max_iterations"]):
        thought = create_thought_summary(step, executor["observations"])
        action = choose_react_action(step, thought, executor["observations"])

        if action.get("type") == "finish":
            report = build_executor_report(step, executor, status="success")
            return append_executor_report(state, report)

        permission = check_tool_permission(
            user_role=state["user_role"],
            agent_name=state["agent_name"],
            tool_name=action["tool"],
            payload=action["args"],
        )
        if permission.action == "deny":
            report = build_executor_report(step, executor, status="permission_denied")
            return append_executor_report(state, report)
        if permission.requires_human_confirm:
            report = build_executor_report(step, executor, status="human_confirm_required")
            return append_executor_report(state, report)

        observation = execute_action_via_gateway(action)
        executor["observations"].append(observation)
        executor["react_trace"].append(build_trace_item(iteration, thought, action, observation))

        if step_success(step, executor["observations"]):
            report = build_executor_report(step, executor, status="success")
            return append_executor_report(state, report)

    report = build_executor_report(step, executor, status="max_iterations_reached")
    return append_executor_report(state, report)
```

## Tool Gateway

The tool gateway is the only place where actions become real tool calls.

It keeps existing behavior:

- MCP tool invocation through `call_codeagent_mcp_tool`.
- Tool registry schema validation.
- Agent Profile and RBAC decisions.
- `readonly_sql_query` human-confirmation behavior.
- Tool audit and observability metrics.
- Sensitive data masking.

The gateway returns Observations in this normalized shape:

```json
{
  "tool_name": "deepresearch_retrieval",
  "status": "success",
  "payload": {},
  "result": {},
  "duration_ms": 120,
  "permission_action": "allow",
  "requires_human_confirm": false,
  "risk_level": "low"
}
```

## PlanStep Mapping

Old fixed nodes become Planner-created step types:

- `retrieval` becomes a step using `deepresearch_retrieval`, `knowledge_search`, `api_doc_search` or `search_knowledge_base`.
- `code_analyst` becomes a step using `code_symbol_search`, `call_graph_query`, `grep_search_pattern` and `view_source_code`.
- `tool_executor` becomes one or more runtime investigation steps using `log_query`, `fetch_latest_logs`, `ticket_query`, `error_code_query` or `readonly_sql_query`.
- `reviewer` becomes Planner evaluation plus step-level Executor success checks.
- `writer` becomes Planner finalization.

Example plan for a project debugging question:

```json
[
  {
    "id": "step-1",
    "title": "Collect evidence",
    "objective": "Retrieve project and documentation evidence relevant to the reported behavior.",
    "allowed_tools": ["deepresearch_retrieval", "search_knowledge_base", "knowledge_search"],
    "success_criteria": ["retrieval_quality.status is sufficient"],
    "expected_observations": ["retrieved_context", "research_evidence", "retrieval_quality"],
    "risk_level": "low",
    "max_iterations": 3,
    "status": "pending"
  },
  {
    "id": "step-2",
    "title": "Inspect code path",
    "objective": "Find concrete routes, services, symbols and call graph evidence.",
    "allowed_tools": ["code_symbol_search", "call_graph_query", "grep_search_pattern", "view_source_code"],
    "success_criteria": ["at least one cited code reference is found"],
    "expected_observations": ["code_refs", "source_snippets", "call_graph"],
    "risk_level": "low",
    "max_iterations": 4,
    "status": "pending"
  },
  {
    "id": "step-3",
    "title": "Check runtime symptoms",
    "objective": "Inspect logs or known incidents when the question describes an error or production symptom.",
    "allowed_tools": ["fetch_latest_logs", "log_query", "error_code_query", "ticket_query"],
    "success_criteria": ["runtime observation supports or rules out the suspected symptom"],
    "expected_observations": ["log_summary", "known_error", "ticket_samples"],
    "risk_level": "medium",
    "max_iterations": 2,
    "status": "pending"
  }
]
```

## LangGraph Shape

Target graph:

```text
START
  -> planner
  -> direct_llm               when route_type == direct_llm
  -> executor_react           when route_type == plan_executor and a step is ready
  -> planner                  after each ExecutorReport
   -> human_confirm_required   when a step needs confirmation
  -> blocked                  when evidence or permissions block progress
  -> END                      when final answer is generated
```

Conditional routing:

```python
def route_after_planner(state):
    status = state.get("workflow_status")
    if status == "direct_answer_ready":
        return "direct_llm"
    if status in {"plan_created", "plan_step_ready", "plan_revised"}:
        return "executor_react"
    if status == "answer_generated":
        return "complete"
    if status in {"block_due_to_missing_evidence", "permission_denied"}:
        return "blocked"
    if status == "human_confirm_required":
        return "human_confirm_required"
    return "blocked"
```

## SSE Events

Keep existing event names where possible so the console does not break. Add new events for the clearer architecture:

- `plan_created`: Planner generated the initial ordered plan.
- `plan_step_started`: Executor started one PlanStep.
- `react_thought_recorded`: internal Thought summary captured.
- `react_action_started`: one Action has been selected and is about to run.
- `react_observation_received`: tool result was received.
- `executor_reported`: Executor returned a step report.
- `plan_revised`: Planner revised remaining steps after feedback.
- `plan_completed`: Planner has enough reports to finalize.

Existing events remain compatible:

- `mcp_tool_call_started`
- `mcp_tool_call_completed`
- `context_retrieved`
- `tool_call_started`
- `tool_call_completed`
- `risk_reviewed`
- `answer_generated`
- `completed`
- `failed`

## Error Handling

- If `retrieval_quality.status != sufficient`, Planner can either replan one focused retrieval step or block at `retrieval_gate`.
- If a tool returns `requires_human_confirm`, Executor stops the current step and Planner returns `human_confirm_required`.
- If RBAC returns deny, Executor reports `permission_denied`; Planner must not route around it with a different tool for the same protected action.
- If max iterations are reached, Executor reports gaps and confidence; Planner decides whether another step can resolve the gap.
- If the MCP service fails, the Observation records the failure and Planner decides whether fallback local evidence is enough.

## Testing

Unit tests:

- Planner creates stable `PlanStep[]` for direct answer, debugging, API investigation and runtime incident queries.
- Executor stops on success criteria.
- Executor stops on `permission_denied`, `requires_human_confirm` and max iterations.
- Tool gateway preserves RBAC, audit payloads and readonly SQL confirmation.
- Planner blocks when DeepResearch quality is insufficient and no replan remains.

Integration tests:

- `stream_codeagent_workflow_events()` emits plan, ReAct and final answer events in order.
- Existing `/api/v1/code-agent/tasks` async worker path still persists events and final task result.
- Existing task event replay and SSE follow still render old-compatible events.
- Direct general-knowledge questions still bypass project retrieval and tools.

Regression tests to keep:

- CodeAgent intent routing.
- Runtime API.
- Task events and SSE.
- RBAC and tool audit.
- MCP service and MCP tools.
- DeepResearch evidence gate.

## Implementation Scope

This is one implementation project, but it should be split into small commits:

1. Add Planner/Executor state contracts and helper builders.
2. Implement Planner plan creation and decision evaluation.
3. Implement Executor ReAct loop and normalized observations.
4. Route all tool execution through the gateway.
5. Replace current `agent_core` loop with Planner/Executor graph.
6. Update SSE event emission and console adapter expectations if needed.
7. Update docs and tests.

Out of scope:

- New external tools.
- Multi-agent parallel executors.
- Changing public API routes.
- Changing Redis queue shape.
- Replacing the model provider.
- Removing current DeepResearch retrieval internals.

## Acceptance Criteria

- The main graph is visibly split into Planner and Executor roles.
- Executor executes each PlanStep through explicit ReAct traces.
- Planner can continue, revise, finish, block or request human confirmation based on ExecutorReport.
- Existing API, worker, PostgreSQL persistence, Redis queue, RBAC and MCP tool contracts remain stable.
- SSE clients can still replay progress and see the new plan/ReAct events.
- Evidence gate remains hard: insufficient retrieval evidence cannot reach final answer generation unless the route is explicitly `direct_llm`.
- Tests cover direct answer, successful plan execution, evidence block, tool permission denial and human confirmation.
