# Durable Agent Execution

## Approved intent

The user requested implementation of the three proposed improvements: per-turn
checkpoints, business idempotency and reconciliation for side effects, and atomic
execution intent/result/state/audit persistence. Implement inline, preserving the
existing dynamic AgentRuntime, ToolPolicyGateway, Redis Streams, task state CAS,
confirmation API, tenant boundaries, and WebSocket replay.

## Recovery contract

Persist a versioned snapshot at each model decision and tool outcome. A snapshot
contains task identity, bounded native messages, decisions, observations, the
pending decision, next turn, elapsed execution budget, and any terminal result.
Save the decision before executing its tool. Resume pending work without asking
the model to repeat its decision; reuse a completed tool ledger result. Resume a
terminal result without invoking a model or tool. Reject mismatched/corrupt state,
and enforce the persisted task execution claim at every write and dispatch.
Keep compatibility with existing human-confirmation checkpoints.

## Side effects

Treat apply_patch, run_test and run_build as potentially effectful. Persist an
effect receipt keyed by tenant, tool, and server-derived business operation key.
Key builders and read-only lookup adapters are registered in server code; model
arguments cannot supply execution context or override authorization. Successful
receipts can be replayed across task executions that identify the same operation;
conflicting arguments are rejected. Never resend an executing/unknown effect.
Once an effectful call has entered the provider, transport errors and timeouts are
unknown outcomes. Keep the task waiting for manual review, without approval that
would resend that operation. Reconciliation only performs a provider lookup;
known results repair the receipt and tool ledger and queue continuation; unknown
or unsupported lookups retain manual review. Built-in adapters must never infer
provider success from an unrelated filesystem state.

## Atomic persistence

Use short database transactions. Model decision + checkpoint + event + audit are
one transaction. Tool execution claim + pending checkpoint + audit/event are one
transaction before the external call. Tool result + effect receipt + resulting
checkpoint + audit/event are one transaction afterwards. Persist task dispatch
outbox records with creation/confirmation/retry transitions, then deliver to
Redis at least once. A Redis failure leaves a durable pending dispatch record.
Task claim/terminal transitions, their events, and audit intents commit together.
The WebSocket only reads committed events. Preserve completed results if a task
loses its execution claim, but never let an obsolete worker advance its state.

## Scope and boundaries

Add one Alembic revision for receipt and dispatch tables and unknown tool status.
Do not modify credentials or deployment environment files. Do not replace Redis,
the model protocol, authorization, sandbox, or verifier. Existing task statuses
remain queued/running/waiting_confirmation/completed/failed; manual_review is an
event/reason. No live external side effects are required for verification.

## Acceptance evidence

Prove recovery after a model decision, after a tool commit, and after a terminal
checkpoint; cumulative turn/deadline budgets; tenant/claim isolation; successful
business-key replay across tasks; argument conflicts; lookup-only half-success
repair; unsupported lookup/manual review; callback/commit rollback atomicity;
Redis dispatch failure/retry; creation/confirmation outbox rollback; and migration
upgrade/downgrade. Run the focused tests and full project suite, then obtain one
fresh whole-change review and apply critical/important fixes.
