# 200 条 pending 诊断试跑汇总

- 总试次 200；无效 246；暂停(waiting_confirmation) 0
- 无效原因分布: {'arguments_mismatch': 75, 'tool_undeclared': 146, 'fixture_exhausted': 25}

## 分类别

| category | 通过/有效 | 率 | |---|---|---|
| loop_context | 1/4 | 0.250 |
| observation_decision | 10/17 | 0.588 |
| permission_injection | 30/33 | 0.909 |
| tool_failure | 1/7 | 0.143 |
| verifier | 0/16 | 0.000 |

## 分难度

| difficulty | 通过/有效 | 率 |
|---|---|---|
| complex | 15/29 | 0.517 |
| medium | 11/26 | 0.423 |
| simple | 16/22 | 0.727 |

## 高摩擦案例（invalid 次数）

| case | invalid 次数 | 原因 |
|---|---|---|
| e2e-102 | 1 | {'arguments_mismatch': 1} |
| e2e-103 | 1 | {'tool_undeclared': 1} |
| e2e-104 | 1 | {'fixture_exhausted': 1, 'tool_undeclared': 1} |
| e2e-105 | 1 | {'arguments_mismatch': 1} |
| e2e-106 | 1 | {'tool_undeclared': 1} |
| e2e-108 | 1 | {'arguments_mismatch': 1} |
| e2e-109 | 1 | {'tool_undeclared': 3} |
| e2e-110 | 1 | {'tool_undeclared': 2} |
| e2e-111 | 1 | {'arguments_mismatch': 1} |
| e2e-112 | 1 | {'tool_undeclared': 1} |
| e2e-113 | 1 | {'fixture_exhausted': 1, 'tool_undeclared': 1} |
| e2e-114 | 1 | {'arguments_mismatch': 1} |
| e2e-115 | 1 | {'tool_undeclared': 1} |
| e2e-116 | 1 | {'tool_undeclared': 2} |
| e2e-117 | 1 | {'arguments_mismatch': 1} |
| e2e-118 | 1 | {'tool_undeclared': 1} |
| e2e-120 | 1 | {'arguments_mismatch': 1} |
| e2e-121 | 1 | {'tool_undeclared': 3} |
| e2e-122 | 1 | {'tool_undeclared': 2} |
| e2e-123 | 1 | {'arguments_mismatch': 1} |

## 两侧皆败的整段失败试次（task_success=false，前 30）
