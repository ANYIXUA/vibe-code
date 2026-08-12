# CodeAgent 混合 Agent Runtime 时序图

## 动态工具调用与完成门禁

```mermaid
sequenceDiagram
  autonumber
  actor U as User/Console
  participant API as FastAPI
  participant DB as PostgreSQL
  participant Q as Redis Streams
  participant W as Worker
  participant R as AgentRuntime
  participant M as Model Gateway
  participant G as ToolPolicyGateway
  participant L as ToolCallLedger/Outbox
  participant MCP as MCP Client/Server
  participant S as Sandbox/Tool
  participant V as Verifier

  U->>API: POST /code-agent/tasks
  API->>DB: task(runtime=dynamic-agent-v1)
  API->>Q: enqueue(task_id)
  API-->>U: queued task
  Q->>W: consume
  W->>DB: task=running
  W->>R: run(AgentRunRequest)
  R->>M: bounded messages + tool schemas
  M-->>R: structured call_tool
  R-->>DB: tool_call_started event
  R->>G: ToolCallRequest(canonical call id)
  G->>G: schema + context + RBAC + risk
  G->>L: create/check ledger + decision outbox
  L->>DB: same transaction
  G-->>R: allow
  R-->>DB: tool_policy_decided event
  G->>MCP: execute registered tool
  MCP->>S: bounded call
  S-->>MCP: result
  MCP-->>G: redacted bounded result
  G->>L: CAS succeeded + result outbox
  G-->>R: Observation
  R-->>DB: tool_call_completed event
  R->>M: Observation + bounded context
  M-->>R: structured finish
  R->>V: proposed answer + evidence
  alt evidence incomplete
    V-->>R: required next actions
    R-->>DB: verification_failed
    R->>M: public correction feedback
  else evidence accepted
    V-->>R: accepted
    R-->>DB: verification_passed
    R-->>DB: answer_generated
    R-->>DB: completed + result
    W->>DB: task=completed
    U->>API: WebSocket authenticate + replay/follow
    API-->>U: sanitized ordered events
  end
```

## 人工确认与 checkpoint 恢复

```mermaid
sequenceDiagram
  autonumber
  actor U as User/Console
  participant API as FastAPI
  participant Q as Redis Streams
  participant W as Worker
  participant R as AgentRuntime
  participant G as ToolPolicyGateway
  participant DB as PostgreSQL
  participant MCP as MCP

  W->>R: run task
  R->>G: high-risk ToolCallRequest
  G->>DB: create/check Ledger + decision outbox
  G-->>R: ask / waiting_confirmation
  R->>DB: save checkpoint(pending_tool_call_id)
  R->>DB: checkpoint_saved event
  R->>DB: human_confirm_required event + task waiting
  Note over W,Q: no retry and no DLQ
  API-->>U: WebSocket confirmation card + one-time token
  U->>API: POST confirm(approve/reject, token)
  API->>DB: validate owner/tenant/tags/token/state
  API->>DB: CAS approved or canceled; destroy token hash
  API->>Q: requeue same task
  Q->>W: consume
  W->>DB: read latest checkpoint + canonical call
  alt approved
    W->>R: resume checkpoint + exact Ledger call
    R->>DB: checkpoint_resumed event
    R->>G: same tool_call_id
    G->>MCP: execute once
    MCP-->>G: result
    G->>DB: Ledger succeeded + outbox
  else rejected
    W->>R: resume canceled call
    R->>DB: safe terminal result
    Note over R,MCP: MCP is never called
  end
  U->>API: duplicate confirm
  API-->>U: 409 already consumed
```

## Sandbox 修改链路

```mermaid
sequenceDiagram
  participant R as AgentRuntime
  participant G as ToolPolicyGateway
  participant MCP as MCP Server
  participant B as Workspace Boundary
  participant S as Sandbox
  participant V as Verifier

  R->>G: apply_patch(arguments)
  G->>G: schema/RBAC/risk/confirmation
  G->>MCP: approved call
  MCP->>B: resolve + link + TOCTOU checks
  B->>S: isolated patch
  S-->>R: patch Observation
  R->>G: git_diff(fixed args)
  G->>MCP: governed call
  MCP->>B: host read-only diff backend
  B-->>R: diff Observation
  R->>G: run_tests or run_build
  G->>MCP: governed call
  MCP->>S: no-network constrained execution
  S-->>R: exit status + bounded output
  R->>V: finish with patch/diff/test evidence
  V-->>R: accept or require missing evidence
```
