# Agent E2E evaluation

- Status: `smoke_only`
- Dataset / scorer: `agent_e2e.v1` / `agent_e2e.scorer.v5`
- Model: `qwen3:4b-instruct-2507-q4_K_M`; runtime commit: `fe1605256c728f7d613af332755a78be0dbf7a73`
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

- Scorable runs / completed: 24 / 28
- Provisional scorable pass rate: `0.7916666666666666`
- Invalid fixture runs: 4
- Unmatched fixture calls: 10
- Mismatch reasons: `{"arguments_mismatch": 2, "fixture_exhausted": 3, "tool_undeclared": 5}`

**Caution:** pending-review runs are smoke tests only and never prove quality.

## Approved category denominators

No reviewed case results; `not_measured`.
