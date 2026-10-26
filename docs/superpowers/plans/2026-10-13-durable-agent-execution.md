# Durable Agent Execution Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan inline task by task. Steps use checkbox syntax for tracking.

**Goal:** Recover AgentRuntime at each turn, protect effects through durable business receipts, and commit execution facts atomically.

**Architecture:** Reuse the existing checkpoint and tool ledger. Add focused stores for runtime snapshots, effect receipts, and Redis dispatch outbox. Keep provider calls outside transactions and use the existing task/tool compare-and-swap transitions.

**Tech Stack:** Python, SQLAlchemy, FastAPI, Alembic, Redis Streams, pytest.

**Spec:** ../specs/2026-10-13-durable-agent-execution-design.md

## Global Constraints

- Preserve AgentRuntime, ToolPolicyGateway, Redis Streams, task CAS, confirmation, tenant boundaries, and WebSocket replay.
- Keep task statuses queued/running/waiting_confirmation/completed/failed; manual_review is an event/reason.
- Provider calls must execute outside database transactions.
- Unknown side effects must never be automatically resent.
- Do not modify credentials or deployment environment files.

## Review Focus

- A stale worker returns after a replacement claim: record a provider fact but do not overwrite task progress.
- A pending snapshot or receipt has a different tenant, actor, tool, arguments, or business scope: reject recovery.
- A receipt is uncertain and lookup is missing, times out, or returns malformed data: park for manual review without resend.
- A database callback fails after staging ledger/checkpoint/events: roll back all corresponding facts.
- Redis accepts a dispatch before a local acknowledgement crash: duplicate delivery must not duplicate work.

## Task 1: Per-turn runtime checkpoint recovery

**Files:** Modify app/services/codeagent_agent_runtime.py and app/services/codeagent_tool_call_store.py; create app/services/codeagent_execution_store.py and tests/test_codeagent_durable_execution.py.

**Interfaces:** Produce versioned snapshot save/load helpers using the persisted tenant/task/execution claim. Snapshots store bounded messages, observations, decisions, pending decision, next_turn, elapsed_seconds, and terminal event. Existing confirmation snapshots remain readable.

- [x] Write behavior tests for interruption after a model decision and after a tool result; recover with no repeated decision/tool and preserve final evidence.
- [x] Run tests and observe the missing checkpoint/recovery failures.
- [x] Implement snapshot validation, saving at decision/outcome/terminal boundaries, and pending/terminal recovery.
- [x] Test cumulative budgets and corrupt/cross-tenant/obsolete-claim state; run checkpoint/runtime/verifier suites.
- [x] Commit checkpoint deliverable and record evidence in the ledger.

## Task 2: Durable business effect receipts and reconciliation

**Files:** Modify app/db/models.py, app/services/codeagent_tool_gateway.py, app/services/codeagent_mcp_tools.py and app/workers/codeagent_worker.py; create app/services/codeagent_side_effects.py, tests/test_codeagent_side_effects.py and an Alembic revision.

**Interfaces:** Server-registered effect adapters derive operation keys from trusted task scope and canonical arguments; optional lookup callbacks return a validated MCPToolResult. Receipt claim/replay/result functions operate in caller transactions. Reconciliation returns repaired/manual_review/skipped counts and never calls a sending adapter.

- [x] Write failing tests for same-operation replay across tasks, argument conflict, unknown outcome without resend, lookup repair, and tenant separation.
- [x] Implement receipt schema, conservative default adapters for effectful sandbox tools, atomic claims/results, and unknown outcome handling.
- [x] Resume repaired pending checkpoints and retain unsupported/unknown lookups for manual review; test obsolete claims and lookup races.
- [x] Test the new migration upgrade/downgrade and existing permissions/confirmation behavior.
- [x] Commit effect deliverable and ledger verification.

## Task 3: Atomic execution facts and task dispatch

**Files:** Modify execution store, gateway, event sink, persistence, API task routes, worker and migration; create app/services/codeagent_dispatch_outbox.py and tests/test_codeagent_execution_atomicity.py.

**Interfaces:** Commit decision/intent/result checkpoints, task events, and audit intents together. Internally persisted AgentEvents carry a private persistence identity so the Worker sink reuses committed events. Task creation/confirmation/retry writes dispatch intent before Redis delivery; flush handles at-least-once delivery and failures.

- [x] Write failing rollback tests for model/intent/result and task creation/confirmation, plus Redis outage and duplicate delivery.
- [x] Add transactional callbacks at gateway execution boundaries; keep external execution outside transactions and guard task writes by execution claim.
- [x] Persist lifecycle events/audit and terminal result with task transitions; deduplicate terminal message delivery.
- [x] Integrate durable dispatch with API and Worker retry/recovery and verify event replay.
- [x] Run focused suites and full pytest; record any environmental skips/failures explicitly.
- [x] Obtain fresh whole-change review, fix important findings with RED/GREEN tests, and run affected/full verification as needed.
- [x] Commit changes; safely apply the reviewed patch to the original checkout without touching unrelated work; deliver migration/runbook/evidence.
