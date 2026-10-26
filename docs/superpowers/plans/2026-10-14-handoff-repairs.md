# Agent backend handoff repair plan

**Goal:** Fix the five reproduced defects in the 2026-10-14 handoff audit and close the task state, cancellation, lease, and model accounting gaps on the existing execution path.

**Architecture:** Preserve Task API → durable dispatch → Worker → AgentRuntime → governed tools, checkpoint facts, claim fencing, and persisted WebSocket events. Provider calls remain outside database transactions. Unknown side effects are never resent automatically.

**Tech stack:** FastAPI, SQLAlchemy, Alembic, Redis Streams, React; SQLite unit tests and isolated PostgreSQL/Redis acceptance.

**Spec:** `D:/Temp/vibe-code-agent-backend-review-20261014.md`, based on the user-provided handoff document. User authorized implementation on 2026-10-14.

## Global constraints

- Continue from the current uncommitted delivered implementation. Preserve unrelated user edits, especially `opencode.json`, container/configuration files, and existing documents. Baseline snapshots live in ignored `.superpowers/sdd/2026-10-14-handoff-repairs/`.
- Do not migrate the user's business database or call a real model/business provider during verification.
- Write failure regressions before code; verify meaningful behavior and concurrency on the real database where applicable.
- Terminal tasks are immutable. A rerun creates a new task. Cancellation preserves any provider facts already obtained.
- Governance reports distinguish configured, implemented, and enabled controls. Unknown cost/usage is retained conservatively; never invent provider pricing or imply unsupported fallback exists.

## Tasks

1. [x] **Attempt events and replay.** Separate attempt failure from terminal failure; drain all persisted pages before ending the stream according to task status. Keep old histories readable. Fix UI task lifecycle projection. Test retry-success, history from zero/cursor, pagination, and frontend reconnection.
2. [x] **Model boundary.** Add typed provider errors, permanent/transient classification, one bounded retry owner and deadline. Add outbound redaction, prompt/output limits, durable atomic quota reservation and usage/cost call ledger. Preserve task/turn/attempt identity. Report unsupported controls truthfully. Test no HTTP on quota denial, concurrent quota admission, conservative unknown usage, and failure metadata.
3. [x] **Side-effect reconciliation.** Normalize success, definite failure, and unknown distinctly. Atomically record definite failure for every linked call and resume safe decision processing without resending. Test shared keys, timeout/unknown, permanent rejection, and no duplicate send.
4. [x] **Task controls.** Centralize legal transitions, enforce retry limits for recovery and direct stale message claims, add explicit claim-bound lease/heartbeat and cancellation intent/safe points. Add migration, cancellation endpoint and tests for races, terminal protection, heartbeat freshness, and old-claim isolation.
5. [x] **Operations.** Make DLQ transport replay and new-task rerun explicit, document retention boundaries, add isolated PostgreSQL/Redis CI acceptance. Add safe retention only where a proven acknowledgement/terminal-state boundary exists; preserve unresolved receipts and active events/checkpoints.
6. [x] **Acceptance and review.** Run focused and full Python/frontend checks; real Docker and isolated PostgreSQL/Redis migration/concurrency acceptance; obtain a fresh whole-change review and address substantive findings. Record actual commands/results and remaining limits.

## Shared interfaces / ownership

- Root owns Worker, Runtime, persistence, task models/migration, cancellation routes (coordinate with event route edits).
- Event implementer owns WebSocket route function, frontend event projection/controller and relevant tests; supplies the Worker event contract to root.
- Model implementer owns model gateway, model governance module/models in a separate module, configuration additions, and tests; root integrates task context and migration registration.
- Side-effect implementer owns reconciliation code and related tests.

## Review focus

Cancellation during provider execution; stale Worker late completion; heartbeat versus recovery compare-and-swap; retry multiplication; historical failed events before later success; more than one replay page; quota concurrency and process restart; provider missing/invalid usage; definite-failure reconciliation across shared keys; migration upgrade/downgrade preserving unresolved facts; existing user configuration drift.
