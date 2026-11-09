# P2-Flow-06 Implementation Plan

> Execute inline in the existing experiment worktree. User's full P2-Flow-06 request is the binding specification; no approval handoff or human-review work is required.

**Goal:** Reproduce candidate loading → simulated review → test publication → CLI → real local Qwen AgentRuntime → automatic grading → historical paired comparison → report.

**Architecture:** A test-only publisher and CLI wrapper in this directory; the schema-compatible catalog remains a byte-identical pending input. Simulated approval lives solely in an envelope with `simulated=true`, `test_only=true`, `not_for_formal_gold=true`. The existing CLI runs it with `--include-pending`, so official metrics remain unmeasured.

**Tech Stack:** Existing Python environment, agent_e2e.v1 / scorer.v5, local Ollama Qwen, frozen r4 FixtureMCP, in-memory SQLite.

## Constraints and decisions

- No production edits, fixture edits, historical overwrite, human signatures, official approval, resume claims or new human review packets.
- All new writes stay below reports/p2-flow-06; reruns require a fresh child directory.
- New live trials: all 12 r4 cases, one repeat, current baseline commit bea6ca2, 45s HTTP / 60s runtime budgets, temperature=0.
- Reuse and recompute the historical same-session 28+28 paired arms; verify historical SHA manifests, provenance, schema/scorer/model identity and source hashes. Do not rerun or modify the Improved runtime.
- New r4 vs historical arms: not_comparable (different cases/fixtures/session). Pilot-exposed holdout is not required for A–G, so no new holdout trials or blind-holdout claim.
- All Pass values mean existing deterministic contract grading only. No semantic certification or human approval is claimed; Invalid follows the existing fixture-mismatch definition.
- No new production publisher exists: existing CLI selection and Flow-04 consistency gate must stay blocked; test-only publication is its own explicit namespace.

## Tasks

- [x] 1. Test publisher safety: exact simulation flags, test identity, null human signature, nonempty unique bound records, SHA tamper rejection, path containment, unchanged pending schema, overwrite refusal.
- [x] 2. Snapshot/hash protected inputs, write simulated review, package manifest/ZIP, schema check, test CLI load, formal CLI selection and existing gate negative controls.
- [x] 3. Run production CLI main in a test wrapper with real local Qwen and frozen fixtures; record HTTP request/response evidence, grade and trace paths; never introduce scripted answers.
- [x] 4. Recompute historical paired metrics from immutable raw traces and verify comparability. Compute live metrics including valid N, Tool Calling outcomes, Verifier rejections, mean/P95.
- [x] 5. Render full report, verify protected sources and history unchanged, seal all artifacts in versioned SHA-256 registry, verify A–G and stop.

## Review focus

Missing flags or fake human identity must fail; edited payload or manifest must fail; outside-package paths must fail; no eligible formal candidate must call the model; differences in historical model/scorer/catalog/source must yield not_comparable; live r4 results must never be pooled with historical paired or exposed holdout results.

## Execution ledger

- Existing pre-task dirty review JSONL and historical reports retained; no production changes, commits or pushes.
- Live 12/12 completed; 49 HTTP requests, 48 responses, 1 transport exception handled by runtime; automatic contract verdicts 0 Pass / 9 Fail / 3 Invalid.
- Historical 28+28 raw trials reused and recomputed identically; comparable within the historical pair, not comparable to new r4 cases.
- Independent code-agent review identified two validation gaps. Reproduced 2 failing regression tests, tightened sealed verification and null-human-identity checks; preserved preregistered helper snapshots and recorded harness-only deviations.
- First postprocessing falsely treated two pre-existing gitignored review-evidence files as newly created. Both match the pre-experiment historical SHA inventory. Added regression (RED→GREEN), expanded future snapshots, retained the failed draft under postprocessing-attempt-1. No trial repeated or trace edited.
- Final relevant suite: 54 passed. A–G true; original 1136 protected files plus two historically hashed omitted files unchanged; new formal files 0; formal Gold 0 and gate BLOCKED.
