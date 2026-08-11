# CodeAgent Context Trust and Budgets Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add deterministic tool-result trust tracking and task-scoped cross-tool budgets to ToolPolicyGateway without changing the model tool-calling protocol.

**Architecture:** Successful tool results are classified by a fail-closed policy and persisted on the canonical tool-call ledger. Gateway recomputes task trust from that ledger before static allow decisions, while a transactional budget record table reserves configured count/seconds amounts before execution and reuses the existing confirmation/checkpoint flow for approval-required overruns.

**Tech Stack:** Python 3.11, FastAPI, SQLAlchemy, Alembic, PostgreSQL/SQLite tests, React/Vite, pytest.

## Global Constraints

- `CODEAGENT_CONTEXT_TRUST_ENABLED` and `CODEAGENT_BUDGETS_ENABLED` default to `false`.
- Missing, invalid, stale, or concurrently unstable trust/budget policy files fail closed when their feature is enabled.
- Only succeeded tool calls with `result_trust IN ('untrusted','blocked')` contaminate a task; legacy NULL rows are ignored.
- Context hardening changes only static `allow`; existing `ask` and `deny` decisions never become less restrictive.
- Budget consumption is task-local, idempotent per canonical tool call and bucket/window, and committed before MCP execution.
- Count contributors reserve `1`; seconds contributors declare deterministic `amount` seconds in policy. Reservations are not refunded or recalibrated in this release.
- Budget approval exempts only the current canonical tool call's exceeded bucket set and does not reset accumulated usage.
- No result body, confirmation token, or private argument value is exposed in SSE/Console trust or budget metadata.
- Golden evaluation remains offline, P0 coverage remains 100%, and scenario coverage remains at least 0.80.

---

### Task 1: Schema and feature configuration

**Files:**
- Modify: `app/core/config.py`
- Modify: `app/db/models.py`
- Modify: `app/db/session.py`
- Create: `alembic/versions/20260811_0009_context_trust_budgets.py`
- Test: `tests/test_codeagent_context_budget_migration.py`

**Interfaces:**
- Produces: `CodeAgentToolCall.result_trust: str | None` and `CodeAgentBudgetRecord`.
- Produces settings `codeagent_context_trust_enabled`, `codeagent_budgets_enabled`, `trusted_data_policy_path`, and `budget_policy_path`.

- [ ] **Step 1: Write migration/model tests first**

```python
def test_0009_upgrade_adds_nullable_result_trust_and_budget_records():
    upgrade()
    assert column("codeagent_tool_calls", "result_trust").nullable is True
    assert unique("codeagent_budget_records", "task_id", "bucket_name", "window_key", "tool_call_id")

def test_legacy_null_result_trust_is_not_a_trust_classification():
    assert CodeAgentToolCall(result_trust=None).result_trust is None
```

- [ ] **Step 2: Run the new migration tests and observe failure**

Run: `python -m pytest tests/test_codeagent_context_budget_migration.py -q`

- [ ] **Step 3: Implement migration, ORM, SQLite compatibility, and settings**

```python
class CodeAgentBudgetRecord(Base):
    __tablename__ = "codeagent_budget_records"
    # tenant_id/task_id/bucket_name/tool_call_id/unit/amount/window_key/created_at
```

- [ ] **Step 4: Run migration/model tests to green**

Run: `python -m pytest tests/test_codeagent_context_budget_migration.py tests/test_codeagent_control_plane_models.py -q`

- [ ] **Step 5: Commit the independently testable schema unit**

```text
git add app/core/config.py app/db/models.py app/db/session.py alembic/versions/20260811_0009_context_trust_budgets.py tests/test_codeagent_context_budget_migration.py
git commit -m "feat: add context trust and budget schema"
```

### Task 2: Trusted-data policy and result classifier

**Files:**
- Create: `app/services/codeagent_trusted_data.py`
- Create: `config/trusted_data_policies.json`
- Test: `tests/test_codeagent_trusted_data.py`

**Interfaces:**
- Produces: `TrustedDataDecision(result_trust, reason, policy_version)`.
- Produces: `classify_tool_result(tool_name, arguments, result, *, path=None) -> TrustedDataDecision`.
- Produces: `load_trusted_data_policy(path=None) -> TrustedDataPolicy`.

- [ ] **Step 1: Write failing table-driven DSL and fail-closed tests**

```python
@pytest.mark.parametrize("operator,actual,value,want", [
    ("equal", "a", "a", True), ("notEqual", "a", "b", True),
    ("contains", ["a", "b"], "b", True), ("startsWith", "/mnt/user-data/a", "/mnt/user-data", True),
    ("regex", "alice@example.com", r"@example\\.com$", True),
])
def test_condition_operators(operator, actual, value, want): ...

def test_wildcard_path_matches_any_nested_value(): ...
def test_unmatched_tool_is_untrusted(): ...
def test_missing_or_wrong_version_policy_raises_policy_unavailable(): ...
```

- [ ] **Step 2: Run tests and confirm classifier symbols are missing**

Run: `python -m pytest tests/test_codeagent_trusted_data.py -q`

- [ ] **Step 3: Implement strict v1 parser, nested wildcard extraction, all seven operators, first-match classification, and policy version hashing**

```python
@dataclass(frozen=True)
class TrustedDataDecision:
    result_trust: Literal["trusted", "untrusted", "blocked"]
    reason: str
    policy_version: str
```

- [ ] **Step 4: Run classifier and policy availability tests**

Run: `python -m pytest tests/test_codeagent_trusted_data.py tests/test_policy_availability.py -q`

- [ ] **Step 5: Commit the classifier unit**

```text
git add app/services/codeagent_trusted_data.py config/trusted_data_policies.json tests/test_codeagent_trusted_data.py
git commit -m "feat: classify tool result trust"
```

### Task 3: Ledger-derived context trust

**Files:**
- Create: `app/services/codeagent_context_trust.py`
- Test: `tests/test_codeagent_context_trust.py`

**Interfaces:**
- Produces: `ContextTrustState(context_is_trusted, boundary_tool_call_id, boundary_tool_name, ledger_updated_at)`.
- Produces: `evaluate_context_trust(db, task_id, *, enabled=True) -> ContextTrustState` and `clear_context_trust_cache(task_id=None)`.

- [ ] **Step 1: Write failing tests for first boundary, failed/denied exclusion, NULL legacy rows, cache hit, and updated-at invalidation**

```python
def test_first_succeeded_untrusted_result_is_boundary(): ...
def test_failed_and_denied_rows_do_not_contaminate(): ...
def test_cache_reloads_when_ledger_watermark_changes(): ...
```

- [ ] **Step 2: Run tests and verify failure**

Run: `python -m pytest tests/test_codeagent_context_trust.py -q`

- [ ] **Step 3: Implement one ordered projection query per reload and process-local per-task cache**

```python
def evaluate_context_trust(db: Session, task_id: str, *, enabled: bool = True) -> ContextTrustState:
    rows = db.query(CodeAgentToolCall.tool_call_id, CodeAgentToolCall.tool_name, CodeAgentToolCall.result_trust, CodeAgentToolCall.updated_at).filter(...).order_by(...).all()
```

- [ ] **Step 4: Run context tests to green**

Run: `python -m pytest tests/test_codeagent_context_trust.py -q`

- [ ] **Step 5: Commit the context trust unit**

```text
git add app/services/codeagent_context_trust.py tests/test_codeagent_context_trust.py
git commit -m "feat: derive task context trust from ledger"
```

### Task 4: Transactional budget policy and ledger

**Files:**
- Create: `app/services/codeagent_budget_ledger.py`
- Create: `config/budget_policies.json`
- Test: `tests/test_codeagent_budget_ledger.py`

**Interfaces:**
- Produces: `BudgetCheck(allowed, requires_approval, exceeded, usages, policy_version)`.
- Produces: `evaluate_and_consume_budget(db, *, tenant_id, task_id, tool_call, tool_name, approved_overage=False) -> BudgetCheck` with `commit=False` semantics.
- Produces usages shaped as `{bucket_name, used, requested, limit, unit, window_key, on_exceed}`.

- [ ] **Step 1: Write failing parser, aggregation, idempotency, rolling-window, hard-deny, approval, and concurrent-insert tests**

```python
def test_count_budget_consumes_once_for_same_tool_call(): ...
def test_seconds_budget_uses_configured_reservation(): ...
def test_hard_limit_denies_without_record(): ...
def test_require_approval_reports_used_and_limit(): ...
def test_unique_insert_race_never_consumes_twice(): ...
```

- [ ] **Step 2: Run tests and confirm failure**

Run: `python -m pytest tests/test_codeagent_budget_ledger.py -q`

- [ ] **Step 3: Implement strict policy loading, UTC task/rolling keys, SUM aggregation, idempotent records, nested transaction race handling, and budget outbox builders**

```python
def evaluate_and_consume_budget(..., approved_overage: bool = False) -> BudgetCheck:
    # lock the task row on PostgreSQL; calculate all applicable buckets;
    # return exceed without records, otherwise flush records and outbox in caller transaction.
```

- [ ] **Step 4: Run budget and policy availability tests**

Run: `python -m pytest tests/test_codeagent_budget_ledger.py tests/test_policy_availability.py -q`

- [ ] **Step 5: Commit the budget ledger unit**

```text
git add app/services/codeagent_budget_ledger.py config/budget_policies.json tests/test_codeagent_budget_ledger.py
git commit -m "feat: enforce transactional tool budgets"
```

### Task 5: Gateway integration and confirmation recovery

**Files:**
- Modify: `app/services/codeagent_mcp_tools.py`
- Modify: `app/services/codeagent_tool_gateway.py`
- Modify: `app/services/codeagent_tool_call_store.py`
- Modify: `app/services/codeagent_confirmation.py`
- Modify: `app/api/routes/code_agent.py`
- Test: `tests/test_codeagent_gateway_context_escalation.py`
- Modify: `tests/test_codeagent_tool_gateway.py`
- Modify: `tests/test_codeagent_confirmation_api.py`

**Interfaces:**
- Extends `ToolPolicyDecision` and `ToolObservation` with trust/boundary/budget metadata.
- Adds `SENSITIVE_TOOLS = frozenset({'apply_patch','run_test','run_build','readonly_sql_query'})`.
- Stores budget-approval metadata in `result_summary` while waiting and consumes it exactly once on approved resume.

- [ ] **Step 1: Write failing gateway matrix and end-to-end approval-resume tests**

```python
def test_untrusted_context_changes_sensitive_t2_t3_static_allow_to_deny(): ...
def test_existing_ask_and_deny_are_unchanged(): ...
def test_budget_approval_resumes_same_canonical_call_and_consumes_once(): ...
def test_policy_unavailable_denies_before_ledger_execution(): ...
```

- [ ] **Step 2: Run tests and observe failures**

Run: `python -m pytest tests/test_codeagent_gateway_context_escalation.py tests/test_codeagent_tool_gateway.py tests/test_codeagent_confirmation_api.py -q`

- [ ] **Step 3: Integrate trust after static authorization and budgets after deny but before the atomic approved/received-to-executing transition**

```python
@dataclass(frozen=True)
class ToolObservation:
    ...
    trust: str | None = None
    context_is_trusted: bool = True
    context_sensitive_origin: dict[str, str] | None = None
    budget: dict[str, object] | None = None
```

- [ ] **Step 4: Classify successful bounded results, persist `result_trust`, add classification/escalation/budget outbox events, and preserve idempotent terminal replay**

- [ ] **Step 5: Run all gateway/confirmation/audit tests**

Run: `python -m pytest tests/test_codeagent_gateway_context_escalation.py tests/test_codeagent_tool_gateway.py tests/test_codeagent_confirmation_api.py tests/test_codeagent_audit_outbox.py -q`

- [ ] **Step 6: Commit gateway integration**

```text
git add app/services/codeagent_mcp_tools.py app/services/codeagent_tool_gateway.py app/services/codeagent_tool_call_store.py app/services/codeagent_confirmation.py app/api/routes/code_agent.py tests/test_codeagent_gateway_context_escalation.py tests/test_codeagent_tool_gateway.py tests/test_codeagent_confirmation_api.py
git commit -m "feat: govern tool calls by context trust and budgets"
```

### Task 6: Runtime events, Console, and task cache lifecycle

**Files:**
- Modify: `app/services/codeagent_agent_runtime.py`
- Modify: `app/workers/codeagent_worker.py`
- Modify: `frontend/console/src/reportAdapter.js`
- Modify: `frontend/console/src/reportAdapter.test.js`
- Modify: `frontend/console/src/App.jsx`
- Modify: `frontend/console/src/styles.css`
- Test: `tests/test_codeagent_dynamic_loop.py`

**Interfaces:**
- Emits `context_sensitive_boundary`, `tool_decision_escalated`, `budget_exceeded`, and `budget_approved` as persisted AgentEvents.
- Confirmation card receives `budgetUsage` only; sensitive result/argument/token data stays excluded.

- [ ] **Step 1: Write failing runtime and adapter tests for trust/budget events, badge, and used/limit card data**

```javascript
test("shows trust boundary badge without result content", () => { /* assert state label and no raw result */ });
test("shows budget used and limit on confirmation", () => { /* literal 20/20 */ });
```

- [ ] **Step 2: Run Python and frontend tests and observe failures**

Run: `python -m pytest tests/test_codeagent_dynamic_loop.py -q`

Run: `npm.cmd test -- --run`

- [ ] **Step 3: Add safe Observation fields, conditional AgentEvents, cache cleanup on terminal worker outcomes, adapter mapping, and compact Console UI**

- [ ] **Step 4: Run runtime/frontend tests and production build**

Run: `python -m pytest tests/test_codeagent_dynamic_loop.py tests/test_codeagent_task_events.py -q`

Run: `npm.cmd test -- --run && npm.cmd run build`

- [ ] **Step 5: Commit runtime and Console integration**

```text
git add app/services/codeagent_agent_runtime.py app/workers/codeagent_worker.py frontend/console/src/reportAdapter.js frontend/console/src/reportAdapter.test.js frontend/console/src/App.jsx frontend/console/src/styles.css app/static/console tests/test_codeagent_dynamic_loop.py
git commit -m "feat: surface context trust and budget events"
```

### Task 7: Golden acceptance, documentation, and full verification

**Files:**
- Add: `docs/codeagent-context-trust-and-budgets-design.md`
- Modify: `tests/fixtures/codeagent_golden_scenarios.json`
- Modify: `app/services/codeagent_golden_runner.py`
- Modify: `tests/test_codeagent_golden_scenarios.py`
- Modify: `.env.example`
- Modify: `.env.production.example`

**Interfaces:**
- Adds automated runners/scenarios for untrusted-context write denial and budget-overage approval.
- Documents feature flags and fail-closed policy paths without enabling them by default.

- [ ] **Step 1: Add failing golden cases and required coverage tags**

```json
{"id":"context-untrusted-write-denied","priority":"P0","automated":true,"runner":"context_trust","expected":{"terminal_status":"deny","required_events":["context_sensitive_boundary","tool_decision_escalated"]}}
```

- [ ] **Step 2: Run golden tests and observe missing runner behavior**

Run: `python -m pytest tests/test_codeagent_golden_scenarios.py -q`

- [ ] **Step 3: Implement deterministic offline golden runners and add feature-flag examples/design contract**

- [ ] **Step 4: Run focused acceptance**

Run: `python -m app.cli.evaluate_golden_scenarios --min-coverage 0.80 --require-p0 1.0`

- [ ] **Step 5: Run complete verification**

Run: `python -m compileall app tests alembic`

Run: `python -m pytest -q`

Run: `npm.cmd test -- --run && npm.cmd run build`

- [ ] **Step 6: Inspect migration heads, diff scope, generated static assets, secrets, and worktree status**

Run: `python -m alembic heads && git diff --check && git status --short && git diff --stat main...HEAD`

- [ ] **Step 7: Commit acceptance and documentation**

```text
git add docs/codeagent-context-trust-and-budgets-design.md tests/fixtures/codeagent_golden_scenarios.json app/services/codeagent_golden_runner.py tests/test_codeagent_golden_scenarios.py .env.example .env.production.example docs/superpowers/plans/2026-08-11-codeagent-context-trust-budgets.md
git commit -m "test: cover context trust and budget gates"
```
