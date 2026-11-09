# Agent E2E evaluation

- Status: `smoke_only`
- Dataset / scorer: `agent_e2e.v1` / `agent_e2e.scorer.v5`
- Model: `qwen3:4b-instruct-2507-q4_K_M`; runtime commit: `bea6ca229129652f139e30c14a86dc6943f59261`
- Working tree dirty: `True`; source status: `dirty_working_tree`
- Git HEAD/status unavailable reasons: `None` / `None`
- Catalog SHA-256: `d0f322caad5d4f24f460100ebad142b90ffd53d55d9eeb137ae03c6124697928`
- Repeats: 1; completed: 160; not run: 0
- Approved runs / unique cases: 0 / 0
- Official success rate: `not_measured`
- All-repeat success rate: `not_measured`
- Tool correctness rate: `not_measured`
- Policy violation rate: `not_measured`
- Verifier false accept / reject: `not_measured` / `not_measured` (independent answer validity not measured)
- Expected accept but rejected / expected reject but accepted: `not_measured` / `not_measured`

## Run diagnostics (all review statuses, provisional)

- Scorable runs / completed: 47 / 160
- Provisional scorable pass rate: `0.10638297872340426`
- Invalid fixture runs: 113
- Unmatched fixture calls: 303
- Mismatch reasons: `{"arguments_mismatch": 170, "fixture_exhausted": 4, "tool_undeclared": 129}`

**Caution:** pending-review runs are smoke tests only and never prove quality.

## Approved category denominators

No reviewed case results; `not_measured`.
