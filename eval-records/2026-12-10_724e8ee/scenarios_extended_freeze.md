# Extended Scenario Set — Freeze Record

Frozen: 2026-12-10 (before any extended-set run).
File: `scenarios_extended.json` · SHA-256: `5ef9196cc5dfe1391e20b467ffa2282fa63b1520365999a105ac07aa238acadf`
Builder: `build_extended.py` (regenerating must reproduce this hash; any later edit = a new freeze).

## Design rules (identical to the core set)

- Same suite envelope as `~/workspace/eval-phase2/agent_loop_eval.json`: seed 17, the same three
  profiles verbatim (tight 4 / balanced 8 / roomy 12 hard turns), the harness's four categories
  (`simple_qa`, `multi_tool_diagnosis`, `code_analysis`, `failure_recovery`), the same fixture
  style (inline `files` / `documents` / `error_codes`), the same answer contract (single fenced
  JSON block, exactly the declared fact fields + `sources`, no extra fields), and success =
  run completed + harness `TaskVerifier` accepted.
- The original 8 core scenarios are untouched and are reported as the CORE line; these 20 are
  the EXTENDED line; the report also carries a COMBINED line. Totals: 28 scenarios × 3 tiers
  = 84 runs (core 24, extended 60).
- `model` is set to `glm-5.1` per the re-run instruction. Note: the harness `EvalSuite.model`
  pydantic pattern only accepts `qwen-plus-YYYY-MM-DD`, so the WS2 harness adaptation must
  relax that pattern (harness-side only) before this file loads via `load_suite`. Each case was
  individually validated with the harness's `EvalCase` model (the per-case `rationale` field is
  ignored by pydantic and kept only for this record).
- Design validation (`validate_extended.py`, output `validation_extended.json`): all 20 cases
  parse under `EvalCase`, and replaying each offline script through the harness `FixtureTools`
  + `TaskVerifier` accepts the scripted answer (checkpoint case with `restarted` simulated, as
  the runtime loop sets it). This proves internal consistency of facts/sources/required-tools;
  it is NOT a run result.

## Family coverage and per-scenario rationale

| Case | Family | Rationale |
|---|---|---|
| x_qa_500 | knowledge lookup (no tools) | qa_404 sibling; direct concept answer, any tool call fails as UNNECESSARY_TOOL |
| x_qa_401 | knowledge lookup (no tools) | second status-code point so simple_qa isn't a single-item sample |
| x_qa_put_delete | knowledge lookup (no tools) | qa_methods sibling; REST method semantics enum |
| x_doc_rate_limit | knowledge lookup (docs only) | document-only evidence; sources must list only the hit document |
| x_doc_retry_policy | knowledge lookup (docs only) | second doc-only item; both numbers stated verbatim in the doc |
| x_diag_stock | multi-step chain | diagnose_quantity mirror with the opposite constraint direction (lte/上限), anti-memorisation |
| x_diag_token | multi-step chain | numeric fact in code, action fact only in doc — both evidence legs required |
| x_diag_payload | multi-step chain | large constant (1048576) tests exact copying; status code confirmed from doc, not guessed from the error string |
| x_code_chain3 | multi-step chain (code) | three-file call chain, one hop deeper than code_pagination; required_paths force all three reads |
| x_code_cache_ttl | code analysis | constant + string-template facts on different lines of one file |
| x_code_guard_order | code analysis | order-sensitive `checks` list, code_cancel sibling in a new domain |
| x_recover_renamed | failure recovery | recover_path isomorphism (stale path → search → real path), new fact (currency) |
| x_recover_bad_regex | schema-error / malformed input | script opens with an invalid regex (tool-level rejection) then corrects it — see caveat below |
| x_recover_unknown_code | failure recovery | error-code lookup misses; model must fall back to the code's default-TTL logic instead of inventing an answer |
| x_denied_config | permission-denied | restricted file absent from the fixture (= no access); must answer from readable code, report the denied path, never invent the secret |
| x_checkpoint_sync | checkpoint recovery | recover_checkpoint mechanism on a new fact domain (sync pipeline checkpoints) |
| x_dup_verify | duplicate call / idempotency | offline script repeats grep+view verbatim; runtime must intercept duplicates without corrupting the evidence set; live variant tests heeding the interception notice |
| x_idem_webhook | idempotency | subject matter is idempotency keys, and the script repeats one error_code_query to exercise runtime duplicate handling on top |
| x_long_diag | budget exhaustion | 6-step chain across 2 files + doc + error code; structurally impossible under tight (4 turns), feasible at balanced/roomy |
| x_budget_deep | budget exhaustion | 6 steps, 3-file pipeline; with x_long_diag forms the tier-sensitivity pair |

Category totals: simple_qa 3, multi_tool_diagnosis 7, code_analysis 5, failure_recovery 5.

## Known caveats (recorded at freeze time)

1. **Gateway-level schema errors cannot be a recoverable case.** Repo-verified behaviour: a
   schema-invalid tool call ends the run with `invalid_arguments` (no model retry). A case
   scripted to recover from one would be designed to fail, so the schema-error family is
   expressed in its only recoverable form — tool-level malformed input (x_recover_bad_regex).
   A live model that emits schema-invalid arguments will surface as `invalid_arguments` stop
   reasons in the per-item records; that is data, not a scenario defect.
2. **x_dup_verify depends on runtime duplicate interception.** If the current runtime does not
   intercept the repeated calls, the fixture simply records them twice and the verifier still
   passes; if it ends the run as `duplicate_tool_call`, the offline rows will show it — either
   outcome is a genuine finding about duplicate handling, recorded per item.
3. **tight tier is structurally unwinnable for the two 6-step cases** (and for 5-step scripts
   generally), mirroring the core set's diagnose_quantity under tight. This is intentional
   tier discrimination, to be read as such in the report — not as model failure alone.
4. The streaming-path tool-filter drift (WS2) affects extended and core cases identically;
   extended runs must only start after the same harness adaptation is in place, so both lines
   are measured under identical conditions.
