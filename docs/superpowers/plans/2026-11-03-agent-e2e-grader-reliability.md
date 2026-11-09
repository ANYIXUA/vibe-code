# Agent E2E Grader Reliability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Separate invalid tool fixtures from model failures and remove contradictory grading assumptions in the 30-case smoke suite.

**Architecture:** Keep the real governed AgentRuntime and ToolPolicyGateway intact. Extend only test fixture matching, E2E trace grading, smoke diagnostics, and synthetic candidate contracts; smoke remains unapproved/unofficial.

**Tech Stack:** Python 3.13, unittest/pytest, JSON fixture catalog, GitHub CI.

**Spec:** User-authorized P0/P1 reliability fixes after inspection of `e2e-smoke-004` traces and the E2E source.

## Global Constraints

- Only branch `codex/agent-e2e-eval-20261103`, no main, PR, or merge.
- No changes to production Agent Loop, ToolPolicyGateway, RBAC, or Verifier.
- Synthetic candidate cases remain `pending_review`, never official metrics.
- Preserve failure-closed unmatched MCP behavior and strict identifier matching.

## Review Focus

- Declared fixture with an unexpected search phrase must not count as an executed expected tool.
- Undeclared tool call must remain visible, with a distinct mismatch cause.
- Failed positive workflows must not be graded as successes just because the catalog once allowed `failed`.
- `ask` authorization pauses must not require a tool which was unavailable after pause.
- Unscorable approved runs must not silently inflate official score denominators.

---

### Task 1: Correct trace grading and score eligibility

**Files:** `tests/test_agent_e2e_grader.py`, `app/evals/agent_e2e_grader.py`

**Interfaces:** `grade_case(case, trace)->CaseGrade`; `summarize_results(grades,repeats)->EvaluationSummary`.

- [ ] Add failing tests for fixture mismatch as an invalid harness run, mismatched expected tools not counting as matched, and exclusion from official denominators.
- [ ] Run affected unit tests, inspect RED failures.
- [ ] Implement the minimum invalid-fixture classification and corrected metrics.
- [ ] Run tests, inspect GREEN.
- [ ] Commit isolated task changes to the dedicated branch.

### Task 2: Make search fixture matching explicit and diagnostic

**Files:** `tests/test_agent_e2e_schema.py`, `tests/test_agent_e2e_runner.py`, `app/evals/agent_e2e_schema.py`, `app/evals/agent_e2e_fixture.py`

**Interfaces:** Optional `MCPFixture.arguments_contains` mapping of validated string tool params to case-insensitive substrings; unmatched result includes `fixture_mismatch_reason`.

- [ ] Add failing validation/matcher tests for exact identifiers, contains token, one-shot matching, and mismatch cause.
- [ ] Run affected unit tests to see RED.
- [ ] Implement strict schema and matcher, preserving fail-closed behavior.
- [ ] Run affected tests to see GREEN.
- [ ] Commit isolated task changes to the dedicated branch.

### Task 3: Repair candidate scenarios and actionable prompts

**Files:** `tests/fixtures/agent_e2e_cases.v1.json`, `tests/test_agent_e2e_schema.py`

**Interfaces:** Existing schema contract, optional `arguments_contains` for semantically-variable search tools.

- [ ] Add catalog regression assertions that ask-path contracts are satisfiable and positive cases cannot pass by failing.
- [ ] Run test to see RED.
- [ ] Update 30 candidates: explicit tool actions, case-specific terminal statuses, arguments matching, no optional-arg overconstraints.
- [ ] Validate all 30 candidates and run tests to see GREEN.
- [ ] Commit task changes to the dedicated branch.

### Task 4: Expose smoke diagnostics separately from official metrics

**Files:** `tests/test_agent_e2e_evaluate.py`, `app/cli/evaluate_agent_e2e.py`, `docs/agent-e2e-eval.md`

**Interfaces:** JSON `smoke_diagnostics` and markdown diagnostics; `official_scores` remain approved-only.

- [ ] Add failing report tests for invalid fixture counts and pending-only visibility.
- [ ] Run test to see RED.
- [ ] Implement derived smoke diagnostics without adding pending passes to official rates.
- [ ] Run unit tests and full GitHub CI to see GREEN.
- [ ] Commit and verify dedicated branch head; no PR/merge.
