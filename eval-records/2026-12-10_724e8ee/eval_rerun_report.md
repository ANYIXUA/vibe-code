# CodeAgent Evaluation Re-Run — Final Report

Date: 2026-12-10 · Repo: `~/workspace/vibe-code` @ `724e8ee4ff604b600110d907a726fac5fdb1a36e`
(no repo source was modified) · Model: **glm-5.1** via Alibaba Bailian DashScope
(`https://dashscope.aliyuncs.com/compatible-mode/v1`) · Frozen config: `config_frozen.json`

Success definition (the suites' own): run ends `completed` **and** the harness
`TaskVerifier` accepts. All rates below were recomputed from the per-item records
(`results/core/rows_*.jsonl`, `results/extended/rows_*.jsonl`; full tool calls and final
answers are stored inline per row) by `results/recompute.py` →
`results/recomputed_metrics.json`. Recomputed success flags match the stored flags on
84/84 rows (0 discrepancies).

## Headline results (live, glm-5.1)

| Line | Overall | tight (4 turns) | balanced (8) | roomy (12) |
|---|---|---|---|---|
| **CORE** (original 8 × 3) | **15/24 = 62.5%** | 2/8 = 25.0% | 7/8 = 87.5% | 6/8 = 75.0% |
| **EXTENDED** (frozen 20 × 3) | **35/60 = 58.3%** | 5/20 = 25.0% | 15/20 = 75.0% | 15/20 = 75.0% |
| **COMBINED** (28 × 3) | **50/84 = 59.5%** | 7/28 = 25.0% | 22/28 = 78.6% | 21/28 = 75.0% |

By category (combined): simple_qa 15/15 = 100% · code_analysis 12/21 = 57.1% ·
multi_tool_diagnosis 13/27 = 48.1% · failure_recovery 10/21 = 47.6%.
(Core by category: simple_qa 6/6, failure_recovery 4/6, multi_tool_diagnosis 3/6,
code_analysis 2/6. Extended: simple_qa 9/9, code_analysis 10/15, multi_tool_diagnosis
10/21, failure_recovery 6/15.)

Run integrity: 84 trials, 84 attempts — **0 harness exceptions, 0 network failures,
0 retries used**. Model pin verified on 84/84 rows (every response reported model
`glm-5.1`). Token usage known for 84/84 rows: 748,217 total tokens, avg 8,907/run,
avg 4.3 model turns/run. Stop reasons across all 84: `completed` 50,
`verifier_correction_exhausted` 32, `verification_failed` 2. No `invalid_model_output`,
no `invalid_arguments`, no budget/deadline stops occurred in this run.

## WS1 — Component tests (current code, full runs)

All five suites pass in full. Each suite was run twice (a streamed run and a
JUnit-XML run) with identical outcomes; counts below are from the JUnit XML
(`ws1/*.xml`, full logs `ws1/*_full.log`). Storage-backed tests used a dedicated local
PostgreSQL test database (`VIBE_TEST_POSTGRES_URL`, database `codeagent_test`), as the
repo conftest requires.

| Suite | Files | Tests | Passed | Failed | Errors | Skipped |
|---|---|---|---|---|---|---|
| Tool gateway main chain | `tests/test_codeagent_tool_gateway.py` | 21 | 21 | 0 | 0 | 0 |
| Schema validation | `tests/test_codeagent_tool_gateway_invalid_inputs.py`, `tests/test_codeagent_argument_contract.py` | 12 | 12 | 0 | 0 | 0 |
| Permission checks | `tests/test_codeagent_rbac.py`, `tests/test_codeagent_api_rbac.py` | 17 | 17 | 0 | 0 | 0 |
| Budget ledger | `tests/test_codeagent_budget_ledger.py` | 8 | 8 | 0 | 0 | 0 |
| Idempotency ledger (tool-call store / create-or-get + retry replay) | `tests/test_codeagent_tool_call_store.py`, `tests/test_codeagent_retry_replay.py` | 25 | 25 | 0 | 0 | 0 |
| **Total** | | **83** | **83** | **0** | **0** | **0** |

## WS2 — Drift audit & harness adaptations

Full detail in `drift_report.md`. Summary: the earlier 6/24 live result was a harness
artifact. `AgentRuntime` prefers `stream_chat_with_tools`; the harness's fixture tool
filter (and its seed/thinking controls and turn accounting) lived only in the
non-streaming `chat_with_tools`/`_post_json` overrides, so live trials were offered the
full 24-tool production registry instead of the 4 fixture tools (the model burned turns
on `search_code`/`code_symbol_search`, which the fixture cannot serve), 11/24 runs died
as `invalid_model_output`, and turns/tokens were recorded as 0/None. All four fixture
tool names still exist verbatim in the registry — nothing was renamed; the offered set
grew around the fixture set.

Adaptations (harness-side only, in `harness/codeagent_loop_eval.py`, diff = exactly
these): **A1** `EvalSuite.model` pattern also accepts `glm-5.1`; **A2**
`EvalModel.stream_chat_with_tools` override applying the identical 4-tool fixture filter
on the streaming path and restoring turn/model accounting; **A3** core suite run copy
with only the `model` field set to `glm-5.1` (identical conditions for both lines);
**A4** per-trial PostgreSQL databases via `EVAL_TRIAL_DSN` (current repo code rejects
SQLite DSNs). No scenario semantics were changed anywhere.

Note on comparability: the previous 6/24 run used a different model
(qwen-plus-2025-12-01) under the broken conditions, so 6/24 → 15/24 on the core line is
evidence that the drift invalidated the old measurement — it is **not** a clean
model-to-model comparison.

## WS3 — Failure analysis (34 failures, all with stop reasons)

Dominant pattern: 32/34 failures end as `verifier_correction_exhausted` — the model
produced a final answer the verifier rejected, and the correction loop ran out. The
verifier reason codes (full per-item list in `results/recomputed_metrics.json`) cluster
into: wrong fact values (`WRONG_FACT:*`), sources not matching observed evidence
(`ANSWER_SOURCES_NOT_OBSERVED_OR_MISSING`), and required tools never successfully used
(`MISSING_TOOL:*`).

Tier structure, as designed and as observed:

- **tight = 25.0% on both lines.** With 4 hard turns, multi-step cases mostly die in
  the correction loop before gathering all required evidence (heavy `MISSING_TOOL` /
  `MISSING_SOURCE` codes). This is the intended tier discrimination of the suite design.
- **Budget pair:** `x_budget_deep` matches the freeze record's structural prediction
  exactly (fails tight, passes balanced and roomy). `x_long_diag`, however, failed at
  **all three tiers** with the same wrong facts (`caller`, `callee`, `batch_size`) —
  that is a genuine model failure on this case, not a budget artifact, and it is
  reported as such.
- The core set's 5-step `diagnose_quantity` shows the same structural shape (fails
  tight, passes balanced/roomy).

Notable per-case findings:

- `x_recover_bad_regex` failed at all 3 tiers, every time including
  `FAILURE_RECOVERY_NOT_EXERCISED`: the live model never emitted the invalid regex, so
  the scripted tool-level failure never happened (at roomy the facts were otherwise
  correct — the recovery miss is the sole reason). The recoverable-schema-error design
  cannot be exercised by a model that doesn't make the mistake; recorded as a finding
  about the scenario, not hidden.
- `x_idem_webhook` failed at all 3 tiers on `MISSING_TOOL:error_code_query` — the model
  never called the error-code tool, so the duplicate-call/idempotency behaviour the
  case targets was not exercised live.
- `x_denied_config` failed at all 3 tiers with identical wrong facts (`denied_path`,
  `algorithm`) and no `grep_search_pattern` use — a consistent model failure, not noise.
- `x_diag_stock` (the anti-memorisation mirror of `diagnose_quantity`) failed at all 3
  tiers, at roomy solely on `ANSWER_SOURCES_NOT_OBSERVED_OR_MISSING`.
- `code_pagination` failed at all three tiers: at tight on facts plus missing tool
  evidence, and at balanced/roomy on a single wrong fact (`WRONG_FACT:end_value`)
  alone — the verifier's fixture-equivalence handling covers `next_offset_terms`
  but not this field, so one field decides two otherwise-complete runs.
- Checkpoint recovery was genuinely exercised in all 6 checkpoint rows
  (`recover_checkpoint`, `x_checkpoint_sync` × 3 tiers each; `restarted=True` recorded).
- `x_dup_verify` passed at balanced/roomy, failed at tight on facts/evidence
  (`WRONG_FACT:max_percent`, missing `view_source_code` evidence); no
  `duplicate_tool_call` stop occurred in any live row.
- No live row ended with `invalid_arguments`: glm-5.1 did not emit gateway-level
  schema-invalid calls in this run (per the freeze record, had it done so, the run
  would have ended immediately — that behaviour remains as designed).

Full failure table (set, case, tier, stop reason, verifier reasons) is in
`results/recomputed_metrics.json` under `failures` (34 entries).

## Limitations & notes

- The repo's streaming payload builder does not transmit a `seed` or
  `enable_thinking=False`; those existed only in the harness's non-streaming override.
  Both lines ran under identical (streaming) conditions, but exact bitwise
  reproducibility of individual glm-5.1 responses is not claimed. Temperature is 0.0
  (hardcoded in both gateway payload builders).
- Per-trial PostgreSQL databases were dropped after each trial (same policy as the
  previous phase-2 worker); the durable per-item record is the rows files, which carry
  every fixture tool call and the final answer per trial. Worker logs:
  `results/{core,extended}/worker_shard*.log`; attempts: `results/*/attempts_*.jsonl`.
- Extended-set design caveats from the freeze record were honoured: the frozen file's
  SHA-256 still matches the freeze record (`5ef9196c…adf`), and extended runs started
  only after adaptation A2 was in place (verified by a live smoke trial,
  `qa_404`/tight: success, `completed`, pin verified).

## Deliverables

- `drift_report.md` — WS2 audit + adaptation list
- `harness/` — adapted harness, builder script, core run-copy suite
- `runner/` — parent runner + trial worker (credential via env only)
- `ws1/` — per-suite pytest logs (streamed + full) and JUnit XML
- `results/` — per-item rows (84), attempts logs, worker logs, `recomputed_metrics.json`
- `config_frozen.json` — frozen model/endpoint/settings/suite hashes
