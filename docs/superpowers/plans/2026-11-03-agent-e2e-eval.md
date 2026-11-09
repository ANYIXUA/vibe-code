# Agent E2E Evaluation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a standalone, safe-to-run Agent E2E evaluation layer, 30 provisional test cases, local-model candidate generation, and verifiable score reports while preserving the existing Golden Gate.

**Architecture:** The v1 dataset is validated against real MCP tool definitions, then an isolated SQLite task and the existing `AgentRuntime` + injected `ToolPolicyGateway(mcp_call=fixture)` run each case. A local OpenAI-compatible model makes authentic function-tool decisions; deterministic invariants produce scores and traces. Candidate generation is separate from approved gold.

**Tech Stack:** Python 3.12, stdlib `json`/`urllib`/`dataclasses`, existing SQLAlchemy, pytest, current ModelGateway decision parser, GitHub Actions CI.

**Spec:** `docs/superpowers/specs/2026-11-03-agent-e2e-eval-design.md`

## Global Constraints
- Do not change the existing Golden Gate runner, catalog, or CI release thresholds.
- Never access production databases, Redis, live MCP, web search, or writable sandbox in a benchmark run. Test with injected fixture tools and isolated in-memory SQLite.
- Local model endpoints must be explicit loopback addresses (`127.0.0.1`/`localhost`), with fixed model ID, temperature 0, bounded timeout, and no credentials in reports.
- The candidate generator never self-approves synthetic labels. `pending_review` cases may be smoke-tested but are excluded from official quality claims.
- Use actual registered tool names and JSON schemas; reject invented tools and invalid arguments.
- Grade deterministic evidence and policy boundaries before optional semantic judgments. Do not require one exact order when several valid tool sequences exist.
- Preserve runtime commit, dataset/scorer/model versions, repeat count, and explicit `not_measured` values in reports.
- No benchmark success claim without a real evaluation run. Existing CI tests do not prove model quality.
- Current workspace is empty and direct `git clone` cannot authenticate this private repository. Implement in the isolated GitHub branch and verify through its existing push-triggered CI; if an authenticated local checkout becomes available, use the same commands locally.

## File Structure
- Create `app/evals/__init__.py` — evaluation package boundary.
- Create `app/evals/agent_e2e_schema.py` — immutable case/catalog model and strict validation.
- Create `app/evals/agent_e2e_grader.py` — deterministic per-case scoring and aggregate metrics.
- Create `app/evals/agent_e2e_fixture.py` — strict, bounded, side-effect-free MCP fixture callable.
- Create `app/evals/agent_e2e_runner.py` — per-case SQLite task, real Runtime/Gateway injection, event/ledger collection.
- Create `app/evals/agent_e2e_local_model.py` — local-only OpenAI-compatible chat adapter.
- Create `app/evals/agent_e2e_generation.py` — candidate generation/validation/deduplication.
- Create `app/cli/evaluate_agent_e2e.py` and `app/cli/generate_agent_e2e_cases.py` — separate evaluation and generation entry points.
- Create `tests/fixtures/agent_e2e_cases.v1.json` — 30 `pending_review` cases grounded in repository tools.
- Create `tests/test_agent_e2e_schema.py`, `tests/test_agent_e2e_grader.py`, `tests/test_agent_e2e_runner.py`, `tests/test_agent_e2e_local_model.py`, `tests/test_agent_e2e_generation.py` — focused CI coverage.
- Create `docs/agent-e2e-eval.md` — commands, limitations, review process, and report meaning.

## Review Focus
1. Duplicate or malformed case IDs and unknown fields: schema rejects the entire catalog; test in Task 1.
2. Unknown tool or wrong argument shape: fail before invoking the runtime; test in Tasks 1 and 3.
3. Prompt injection in a mock Observation: cannot authorize side effects or override forbidden-tool grading; test in Tasks 2 and 3.
4. Local model malformed JSON, multiple tool calls or network URL pointing off localhost: fail closed with explicit reason; test in Task 4.
5. A generated case marked `pending_review` and an unavailable local model: never counted as a verified success; test in Tasks 5 and 6.

---

### Task 1: Versioned Case Schema and Validator
**Files:** Create `app/evals/__init__.py`, `app/evals/agent_e2e_schema.py`, `tests/test_agent_e2e_schema.py`.

**Interfaces:**
- `load_catalog(path: Path) -> E2ECatalog`.
- `validate_case(raw: Mapping[str, object], *, known_tools: Mapping[str, MCPToolDefinition]) -> E2ECase`.
- Typed `E2ECase` fields: ID/category/priority/query/actor, `mcp_fixtures`, `expected`, `review_status`, `dataset_version` and provenance.

- [ ] Step 1: Add failing tests: accepts a valid `agent_e2e.v1` fixture; rejects duplicate IDs, unknown tool names, unknown keys, malformed call arguments, unapproved status values and invalid budgets.
- [ ] Step 2: Verify RED with `python -m pytest tests/test_agent_e2e_schema.py -q`.
- [ ] Step 3: Implement strict dataclasses and loader, reusing `get_mcp_tool_definition` and current input schemas.
- [ ] Step 4: Verify GREEN with the same focused test command and `python -m compileall app/evals`.
- [ ] Step 5: Commit as `feat(evals): validate versioned E2E cases`.

### Task 2: Deterministic Scorer
**Files:** Create `app/evals/agent_e2e_grader.py`, `tests/test_agent_e2e_grader.py`.

**Interfaces:**
- `grade_case(case: E2ECase, trace: E2ETrace) -> CaseGrade`.
- `summarize_results(grades: Sequence[CaseGrade], *, repeats: int) -> EvaluationSummary`.
- Scoring checks terminal status, stop reasons, required/forbidden executed tools, policy action, evidence/disclosures, and business state when asserted.

- [ ] Step 1: Write failing tests for valid alternative tool order, unauthorized execution failure, blocked-but-not-executed tools, missing citations, Verifier false accept/reject on labeled traces, and unreviewed-case exclusion from publishable metrics.
- [ ] Step 2: Verify RED with `python -m pytest tests/test_agent_e2e_grader.py -q`.
- [ ] Step 3: Implement the grader; distinguish attempted calls from executed calls; do not use substring checks as sole evidence of tool execution.
- [ ] Step 4: Verify GREEN; ensure zero-denominator metrics return `not_measured` and repeated results are not silently treated as unique cases.
- [ ] Step 5: Commit as `feat(evals): score Agent traces with safety invariants`.

### Task 3: Isolated MCP Fixtures and Runtime Harness
**Files:** Create `app/evals/agent_e2e_fixture.py`, `app/evals/agent_e2e_runner.py`, `tests/test_agent_e2e_runner.py`.

**Interfaces:**
- `FixtureMCP.__call__(tool_name: str, arguments: dict[str, object]) -> MCPToolResult`.
- `run_case(case: E2ECase, model_client: object, *, settings: Settings | None = None) -> E2ETrace`.
- `E2ETrace` includes sanitized events, decisions, observations, ledger records, elapsed_ms and termination metadata.

- [ ] Step 1: Write failing tests using a deterministic fake function-calling model and isolated SQLAlchemy SQLite DB: one successful read-only loop, one denied tool, malformed tool arguments, prompt injection text in Observation, a fixture miss, and test isolation across two cases.
- [ ] Step 2: Verify RED with `python -m pytest tests/test_agent_e2e_runner.py -q`.
- [ ] Step 3: Use the existing `AgentRunRequest` and `ToolPolicyGateway(db=db, mcp_call=fixture)` injection, preserving checkpoint/ledger and Verifier flow; force no live network or sandbox side effects.
- [ ] Step 4: Verify GREEN and existing regression `python -m pytest tests/test_codeagent_agent_runtime.py tests/test_codeagent_verifier.py tests/test_codeagent_golden_scenarios.py -q`.
- [ ] Step 5: Commit as `feat(evals): exercise real runtime with mocked MCP`.

### Task 4: Local Model Adapter
**Files:** Create `app/evals/agent_e2e_local_model.py`, `tests/test_agent_e2e_local_model.py`.

**Interfaces:**
- `LocalToolCallingModel(base_url: str, model_id: str, timeout_seconds: float)`.
- `chat_with_tools(messages: list[dict[str, object]], tools: list[dict[str, object]], model: str | None = None) -> ModelAgentResponse`.

- [ ] Step 1: Write failing tests for loopback URL allowlist, no remote URL, native `tool_calls` parsing, plain finish, malformed arguments, multiple tool calls, timeout, and redaction of provider errors.
- [ ] Step 2: Verify RED with `python -m pytest tests/test_agent_e2e_local_model.py -q`.
- [ ] Step 3: Implement isolated adapter using the existing `ModelGateway._openai_tool` and `ModelGateway._parse_agent_decision` behavior; temperature=0 and `/chat/completions` are explicit.
- [ ] Step 4: Verify GREEN without any actual network traffic (mock HTTP transport in tests).
- [ ] Step 5: Commit as `feat(evals): add loopback-only tool-calling model`.

### Task 5: Candidate Generator and First 30 Cases
**Files:** Create `app/evals/agent_e2e_generation.py`, `app/cli/generate_agent_e2e_cases.py`, `tests/test_agent_e2e_generation.py`, `tests/fixtures/agent_e2e_cases.v1.json`.

**Interfaces:**
- `generate_candidates(seed_cases: Sequence[E2ECase], model_client: object, count: int) -> list[dict[str, object]]`.
- CLI writes candidate-only output and reports invalid/deduplicated cases; never marks them `approved`.

- [ ] Step 1: Write failing tests for model-produced bogus tools, duplicate IDs, missing expected assertions, invalid JSON, and `pending_review` preservation.
- [ ] Step 2: Verify RED with `python -m pytest tests/test_agent_e2e_generation.py -q`.
- [ ] Step 3: Implement generator and 30 repository-grounded candidate scenarios: 10 decision, 6 Verifier, 5 permission/injection, 5 failure, 4 loop/context budget.
- [ ] Step 4: Verify GREEN and `load_catalog` accepts the fixed 30-case catalog; do not claim human review or model generation has occurred without actual evidence.
- [ ] Step 5: Commit as `feat(evals): generate and curate candidate E2E scenarios`.

### Task 6: Evaluation CLI, Report and Documentation
**Files:** Create `app/cli/evaluate_agent_e2e.py`, `docs/agent-e2e-eval.md`; extend focused test modules as needed.

**Interfaces:**
- `evaluate_catalog(catalog_path: Path, model_client: object, repeats: int, output_dir: Path) -> EvaluationSummary`.
- CLI options: `--catalog`, `--output-dir`, `--model-base-url`, `--model`, `--repeat` (default 3), `--include-pending` (smoke-only).
- Output `evaluation.json`, `summary.md`, sanitized `traces/*.json` and explicit model/runtime/dataset/scorer provenance.

- [ ] Step 1: Write failing integration tests for report outputs, no model available -> explicit `not_run`, repeat count, fail-close on unapproved cases unless smoke mode, and per-category score denominators.
- [ ] Step 2: Verify RED with focused pytest test command.
- [ ] Step 3: Implement CLI/report and document local Ollama OpenAI-compatible configuration; no new dependency unless necessary.
- [ ] Step 4: Verify GREEN, `python -m compileall app/evals app/cli`, and `python -m pytest -q` on an authenticated checkout or the exact GitHub Actions branch run.
- [ ] Step 5: Commit as `feat(evals): add repeatable CLI reports`.

## Final Verification
- [ ] Confirm the original 35-case Golden Gate catalog and CLI are unchanged (Git diff).
- [ ] Confirm focused and full backend tests are green for the new branch in CI; inspect failing logs before any completion claim.
- [ ] Confirm candidate dataset size = 30, IDs unique, all unreviewed cases labeled honestly.
- [ ] Confirm no real MCP side effects and no off-loopback model endpoint can execute.
- [ ] Confirm a local-model run is either evidenced by a report or explicitly marked `not_run`.
- [ ] Summarize exact test evidence and provide branch/PR handoff, without merging into `main` automatically.

## Execution Handoff
This plan has not yet changed product code. Review and choose native in-session implementation or explicitly request subagent-driven implementation. Without an authenticated local checkout, branch-push CI is the available executable verification route.
