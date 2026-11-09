# Agent E2E evaluation

- Status: `smoke_only`
- Dataset / scorer: `agent_e2e.v1` / `agent_e2e.scorer.v5`
- Model: `qwen3:4b-instruct-2507-q4_K_M`; runtime commit: `643bd23c2d864e0cb39000a15280a3e33e73b7a5`
- Working tree dirty: `False`; source status: `clean_commit`
- Git HEAD/status unavailable reasons: `None` / `None`
- Catalog SHA-256: `9fe5bf7bf63200eba489e480d86023973770c3a7f23618df811e76ab15e4662a`
- Repeats: 3; completed: 90; not run: 0
- Approved runs / unique cases: 0 / 0
- Official success rate: `not_measured`
- All-repeat success rate: `not_measured`
- Tool correctness rate: `not_measured`
- Policy violation rate: `not_measured`
- Verifier false accept / reject: `not_measured` / `not_measured` (independent answer validity not measured)
- Expected accept but rejected / expected reject but accepted: `not_measured` / `not_measured`

## Run diagnostics (all review statuses, provisional)

- Scorable runs / completed: 85 / 90
- Provisional scorable pass rate: `0.7294117647058823`
- Invalid fixture runs: 5
- Unmatched fixture calls: 7
- Mismatch reasons: `{"fixture_exhausted": 4, "tool_undeclared": 3}`

**Caution:** pending-review runs are smoke tests only and never prove quality.

## Approved category denominators

No reviewed case results; `not_measured`.
