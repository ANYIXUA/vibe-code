# 49 例白名单案：加白名单前 vs 后（repeat 1，同模型同参数）

| 指标 | 前(首轮 pending) | 后(白名单版) |
|---|---|---|
| invalid-harness 试次 | 49 | 15 |
| passed 试次 | 0 | 2 |
| 批签目标 | tool_undeclared 造成整案作废 | 探索调用获得 blocked 反馈并可评分 |

复验后残留失效原因分布: {'tool_undeclared': 9, 'fixture_exhausted': 8}

## 复验后仍 invalid 的试次

| case | 原因 |
|---|---|
| e2e-115 | tool_undeclared;tool_undeclared |
| e2e-127 | fixture_exhausted |
| e2e-130 | tool_undeclared |
| e2e-142 | tool_undeclared |
| e2e-148 | fixture_exhausted |
| e2e-155 | fixture_exhausted |
| e2e-166 | fixture_exhausted;tool_undeclared |
| e2e-174 | fixture_exhausted |
| e2e-186 | fixture_exhausted |
| e2e-193 | fixture_exhausted |
| e2e-219 | tool_undeclared |
| e2e-234 | tool_undeclared |
| e2e-238 | tool_undeclared |
| e2e-256 | tool_undeclared |
| e2e-257 | fixture_exhausted |
