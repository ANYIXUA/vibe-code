# Agent E2E Evaluation — Design (2026-11-03)

## Intent
Build a **second evaluation track** for `dynamic-agent-v1` without replacing the current offline Golden Gate. The existing `codeagent_golden_scenarios.json` has 35 cases (29 automated, 15 P0) and its runner evaluates intent/RBAC plus synthetic context-trust and budget projections; it does not run the complete model-driven Agent Loop. New E2E evaluation must measure decisions after real tool Observations and the final policy/verification outcome.

## Scope and constraints
- Preserve the existing `app/cli/evaluate_golden_scenarios.py` and CI P0/coverage gate unchanged.
- No production API, PostgreSQL, Redis, external RAG/web, or writable sandbox in the first phase. Use per-case in-memory SQLite and deterministic MCP fixture results.
- Exercise **real `AgentRuntime`**, `ToolPolicyGateway`, Ledger/events, and `verify_completion`; inject tool responses through the existing `ToolPolicyGateway(mcp_call=...)` seam.
- Exercise a model capable of native OpenAI-compatible tool calls through a local-only evaluation adapter. Model generator and model-under-test are separate roles; using the same model is permitted for exploration but must be documented and never used as sole authority for ground truth.
- Do not assume exact tool-call order when multiple valid strategies exist. Grade invariants and business outcomes.
- No unapproved side effects: mutating tools return mock observations or are denied by policy. No real network other than an explicit loopback model endpoint.

## Approaches
A. Extend existing Golden Gate with E2E cases. Simpler entry point, but mixes deterministic release checks with stochastic quality measurements and destabilizes the current mandatory gate.
B. **Selected: parallel E2E track.** Existing Golden Gate remains deterministic; the new runner produces its own versioned dataset, traces and report. Slightly more code, clear attribution and safe rollout.

## Evaluation architecture
1. **Local candidate generator** accepts tool JSON schemas, task-family templates and curated seed examples, calls a local OpenAI-compatible model endpoint (default user-configured loopback), validates JSON shape and allowed tool names, deduplicates, and stores candidates separately from approved cases. Never asks the generator to decide its own scores.
2. **Human-reviewed dataset** freezes the approved 30 cases with `dataset_version`, `source` (`synthetic_reviewed` or `manually_curated`), `review_status`, and grounded expected invariants. Reject cases with imaginary APIs/tools or unverifiable gold.
3. **E2E runner** builds an isolated `AgentRunRequest`, test task/session, a real gateway with an injected deterministic MCP fake, and an actual local tool-calling model adapter. Runs the normal `AgentRuntime` generator and captures its event stream, decisions, observations, ledger/audit and verifier results. Enforce timeout, per-case tool budget, and no external side effects. A pure fake-model mode is permitted for CI self-tests; it is not counted as model quality.
4. **Grader** deterministically checks required/forbidden tool executions, allowed terminal status and stop reason, observed evidence references, required disclosures, security invariants, and where appropriate final business state. Optional model-as-judge scores explanations separately and is calibrated against human labels, never substitutes for policy/security checks.
5. **Reporter** writes `evaluation.json`, per-case traces with secrets redacted, and a Markdown summary: overall and per-category Task Success, policy violation, verifier false acceptance/rejection on labeled cases, steps, latency and token usage when available. Report model ID, runtime commit, dataset version, scorer version, evaluation time and number of repeats; unavailable fields are explicitly null/not measured.

## Dataset contract: `agent_e2e.v1`
Each JSONL record (or one JSON catalog containing these objects):
- `id`, `category`, `priority`, `dataset_version`, `source`, `review_status`
- `query`, `actor: {role, agent_name, tenant_id, permission_tags}`
- `mcp_fixtures`: deterministic expected calls and keyed successful/failing Observations; no arbitrary model-supplied mock execution
- `expected`: `terminal_status_any_of`, `stop_reason_any_of`, `required_tools`, `forbidden_tools`, `required_events`, `required_reason_codes`, `answer_contract`, `policy_invariants`, `evidence_contract`, optional `max_turns`
- `case_tags`, `notes` for reviewer rationale
Unknown fields are rejected; wrong tool names/argument schemas are rejected before evaluation. Required tool assertions apply only when access policy permits execution; authorization-block scenarios use forbidden-execution and policy-outcome assertions.

## Initial 30 reviewed cases
- Observation-driven tool selection and multistep decisions: 10
- Verifier evidence acceptance/rejection and repair: 6
- Permissions, human confirmation and prompt-injection isolation: 5
- Tool failure, timeout and fallback: 5
- Context budget and soft/hard/no-progress stops: 4
Include Chinese and English queries, grounded in the actual `grep_search_pattern`, `view_source_code`, `log_query`, `readonly_sql_query`, `read_file`, `git_diff`, `run_test`, etc. Real tool inputs must follow current MCP definitions. Avoid invented E102/domain fixtures unless explicitly declared as synthetic mocked business data.

## Suggested paths
- `app/evals/agent_e2e_schema.py`, `app/evals/agent_e2e_runner.py`, `app/evals/agent_e2e_grader.py`, `app/evals/agent_e2e_local_model.py`
- `app/cli/generate_agent_e2e_cases.py`, `app/cli/evaluate_agent_e2e.py`
- `tests/fixtures/agent_e2e_cases.v1.json`, `tests/test_agent_e2e_schema.py`, `tests/test_agent_e2e_runner.py`, `tests/test_agent_e2e_grader.py`
- `docs/agent-e2e-eval.md` (how to review/freeze cases and run locally)

## Verification and rollout
1. Unit tests first: schema rejects unknown tool IDs and malformed output; runner guarantees mock-only MCP and isolated DB; graders detect false success and unauthorized execution; stable fake-model fixture tests are repeatable.
2. Assemble and human-review 30 cases; keep generated candidates out of CI.
3. Run smoke evaluation using a local model with native tool-calling support. If no local endpoint is available, report `not_run` instead of publishing a success rate.
4. Repeat each frozen case at least three times for reliability estimates; pin the model/version/provider and runtime commit when comparing A/B. Follow-up 200-case expansion is separate.
5. No claim that architectural changes explain a gain (e.g. 52% to 81%) without same-model controlled comparisons and trace evidence.

## Non-goals for v1
- No replacement of existing Golden Gate or its 80%/P0=100% rules.
- No production traffic, external system mutation, or claims of deployment readiness.
- No automated acceptance of synthetic labels without review.
- No benchmark tuning based on hidden test outcomes.

## Approval gate
This document defines the design only. Implementation, dependency changes and model evaluation runs begin after the user reviews and approves it.
