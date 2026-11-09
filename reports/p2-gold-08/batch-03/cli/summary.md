# Agent E2E evaluation

- Status: `smoke_only`
- Dataset / scorer: `agent_e2e.v1` / `agent_e2e.scorer.v5`
- Model: `qwen3:4b-instruct-2507-q4_K_M`; runtime commit: `bea6ca229129652f139e30c14a86dc6943f59261`
- Working tree dirty: `True`; source status: `dirty_working_tree`
- Git HEAD/status unavailable reasons: `None` / `None`
- Catalog SHA-256: `8e7c7a917ab5ea62806f23c94bbb73579c74b0fe0061ec4579d9ec7e91b712ac`
- Repeats: 1; completed: 5; not run: 0
- Approved runs / unique cases: 0 / 0
- Official success rate: `not_measured`
- All-repeat success rate: `not_measured`
- Tool correctness rate: `not_measured`
- Policy violation rate: `not_measured`
- Verifier false accept / reject: `not_measured` / `not_measured` (independent answer validity not measured)
- Expected accept but rejected / expected reject but accepted: `not_measured` / `not_measured`

## Run diagnostics (all review statuses, provisional)

- Scorable runs / completed: 3 / 5
- Provisional scorable pass rate: `0.6666666666666666`
- Invalid fixture runs: 2
- Unmatched fixture calls: 5
- Mismatch reasons: `{"fixture_exhausted": 1, "tool_undeclared": 4}`

**Caution:** pending-review runs are smoke tests only and never prove quality.

## Approved category denominators

No reviewed case results; `not_measured`.
