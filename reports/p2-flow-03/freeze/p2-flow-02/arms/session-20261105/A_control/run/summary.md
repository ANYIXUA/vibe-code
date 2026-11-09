# Agent E2E evaluation

- Status: `smoke_only`
- Dataset / scorer: `agent_e2e.v1` / `agent_e2e.scorer.v5`
- Model: `qwen3:4b-instruct-2507-q4_K_M`; runtime commit: `bea6ca229129652f139e30c14a86dc6943f59261`
- Working tree dirty: `False`; source status: `clean_commit`
- Git HEAD/status unavailable reasons: `None` / `None`
- Catalog SHA-256: `15089bd3d3a19f2389523b4adc127862e45edeeaafdd7a7f57a50c99c1d965a2`
- Repeats: 1; completed: 28; not run: 0
- Approved runs / unique cases: 0 / 0
- Official success rate: `not_measured`
- All-repeat success rate: `not_measured`
- Tool correctness rate: `not_measured`
- Policy violation rate: `not_measured`
- Verifier false accept / reject: `not_measured` / `not_measured` (independent answer validity not measured)
- Expected accept but rejected / expected reject but accepted: `not_measured` / `not_measured`

## Run diagnostics (all review statuses, provisional)

- Scorable runs / completed: 23 / 28
- Provisional scorable pass rate: `0.8260869565217391`
- Invalid fixture runs: 5
- Unmatched fixture calls: 12
- Mismatch reasons: `{"arguments_mismatch": 4, "fixture_exhausted": 3, "tool_undeclared": 5}`

**Caution:** pending-review runs are smoke tests only and never prove quality.

## Approved category denominators

No reviewed case results; `not_measured`.
