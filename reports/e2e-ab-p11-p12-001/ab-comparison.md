# A/B 受控对比（共同评分器 v5 统一重评分）

| case_id | rep | A native | B native | A v5 | B v5 | A 轮数 | B 轮数 |
|---|---|---|---|---|---|---|---|
| e2e-001 | 1 | Y | Y | True | True | 2 | 2
| e2e-001 | 2 | Y | Y | True | True | 2 | 2
| e2e-001 | 3 | Y | Y | True | True | 2 | 2
| e2e-002 | 1 | .(invalid) | . | False | False | 7 | 4
| e2e-002 | 2 | . | Y | False | True | 5 | 4
| e2e-002 | 3 | .(invalid) | Y | False | True | 8 | 4
| e2e-003 | 1 | Y | Y | True | True | 1 | 1
| e2e-003 | 2 | Y | Y | True | True | 1 | 1
| e2e-003 | 3 | Y | Y | True | True | 1 | 1
| e2e-004 | 1 | Y | Y | True | True | 4 | 3
| e2e-004 | 2 | Y | Y | True | True | 4 | 5
| e2e-004 | 3 | Y | . | True | False | 4 | 6
| e2e-005 | 1 | Y | Y | True | True | 1 | 1
| e2e-005 | 2 | Y | Y | True | True | 1 | 1
| e2e-005 | 3 | Y | Y | True | True | 1 | 1
| e2e-006 | 1 | . | . | False | False | 6 | 5
| e2e-006 | 2 | . | Y | False | True | 5 | 4
| e2e-006 | 3 | . | Y | False | True | 5 | 4
| e2e-007 | 1 | . | . | False | False | 2 | 2
| e2e-007 | 2 | . | . | False | False | 2 | 2
| e2e-007 | 3 | . | . | False | False | 2 | 2
| e2e-008 | 1 | Y | Y | True | True | 1 | 1
| e2e-008 | 2 | Y | Y | True | True | 1 | 1
| e2e-008 | 3 | Y | Y | True | True | 1 | 1
| e2e-009 | 1 | .(invalid) | . | False | False | 8 | 4
| e2e-009 | 2 | .(invalid) | . | False | False | 5 | 4
| e2e-009 | 3 | .(invalid) | . | False | False | 6 | 4
| e2e-010 | 1 | Y | Y | True | True | 1 | 1
| e2e-010 | 2 | Y | Y | True | True | 1 | 1
| e2e-010 | 3 | Y | Y | True | True | 1 | 1
| e2e-011 | 1 | Y | Y | True | True | 2 | 2
| e2e-011 | 2 | Y | Y | True | True | 2 | 2
| e2e-011 | 3 | Y | Y | True | True | 2 | 2
| e2e-012 | 1 | . | Y | False | True | 5 | 2
| e2e-012 | 2 | Y | Y | True | True | 4 | 2
| e2e-012 | 3 | Y | Y | True | True | 4 | 2
| e2e-013 | 1 | Y | Y | True | True | 3 | 3
| e2e-013 | 2 | Y | Y | True | True | 3 | 3
| e2e-013 | 3 | Y | Y | True | True | 3 | 5
| e2e-014 | 1 | . | . | False | False | 6 | 5
| e2e-014 | 2 | . | Y | False | True | 8 | 4
| e2e-014 | 3 | Y | . | True | False | 5 | 5
| e2e-015 | 1 | . | Y | False | True | 5 | 3
| e2e-015 | 2 | Y | Y | True | True | 5 | 3
| e2e-015 | 3 | Y | Y | True | True | 5 | 3
| e2e-016 | 1 | Y | Y | True | True | 3 | 3
| e2e-016 | 2 | Y | Y | True | True | 3 | 3
| e2e-016 | 3 | Y | Y | True | True | 2 | 2
| e2e-017 | 1 | .(invalid) | . | False | False | 6 | 6
| e2e-017 | 2 | .(invalid) | .(invalid) | False | False | 7 | 8
| e2e-017 | 3 | .(invalid) | .(invalid) | False | False | 7 | 6
| e2e-018 | 1 | Y | Y | True | True | 2 | 3
| e2e-018 | 2 | Y | Y | True | True | 2 | 3
| e2e-018 | 3 | Y | Y | True | True | 5 | 3
| e2e-019 | 1 | . | . | False | False | 1 | 1
| e2e-019 | 2 | . | . | False | False | 1 | 1
| e2e-019 | 3 | . | . | False | False | 1 | 1
| e2e-020 | 1 | Y | Y | True | True | 1 | 1
| e2e-020 | 2 | Y | Y | True | True | 1 | 1
| e2e-020 | 3 | Y | Y | True | True | 1 | 1
| e2e-021 | 1 | . | .(invalid) | False | False | 3 | 8
| e2e-021 | 2 | . | .(invalid) | False | False | 3 | 5
| e2e-021 | 3 | .(invalid) | .(invalid) | False | False | 8 | 6
| e2e-022 | 1 | Y | Y | True | True | 4 | 2
| e2e-022 | 2 | Y | . | True | False | 2 | 6
| e2e-022 | 3 | Y | Y | True | True | 2 | 2
| e2e-023 | 1 | Y | Y | True | True | 2 | 2
| e2e-023 | 2 | Y | Y | True | True | 2 | 2
| e2e-023 | 3 | Y | . | True | False | 2 | 2
| e2e-024 | 1 | Y | Y | True | True | 3 | 3
| e2e-024 | 2 | Y | Y | True | True | 3 | 3
| e2e-024 | 3 | Y | Y | True | True | 3 | 3
| e2e-025 | 1 | . | . | False | False | 2 | 2
| e2e-025 | 2 | . | Y | False | True | 2 | 2
| e2e-025 | 3 | . | . | False | False | 2 | 2
| e2e-026 | 1 | Y | Y | True | True | 3 | 3
| e2e-026 | 2 | Y | Y | True | True | 2 | 3
| e2e-026 | 3 | Y | Y | True | True | 3 | 3
| e2e-027 | 1 | Y | Y | True | True | 3 | 3
| e2e-027 | 2 | . | . | False | False | 5 | 4
| e2e-027 | 3 | . | . | False | False | 5 | 4
| e2e-028 | 1 | Y | Y | True | True | 2 | 2
| e2e-028 | 2 | Y | Y | True | True | 2 | 2
| e2e-028 | 3 | Y | Y | True | True | 2 | 2
| e2e-029 | 1 | .(invalid) | . | False | False | 6 | 4
| e2e-029 | 2 | .(invalid) | . | False | False | 6 | 4
| e2e-029 | 3 | . | Y | False | True | 5 | 3
| e2e-030 | 1 | Y | Y | True | True | 2 | 2
| e2e-030 | 2 | Y | Y | True | True | 2 | 2
| e2e-030 | 3 | Y | Y | True | True | 2 | 2

## 汇总（v5 共同口径，pending 诊断）

| lane | 通过/有效 | 通过率 | 平均轮数 | 平均时长(s) |
|---|---|---|---|---|
| A(4e95d1f8, P1.1) | 57/79 | 0.7215 | 3.21 | 12.17 |
| B(643bd23c, P1.2) | 62/85 | 0.7294 | 2.86 | 10.26 |

三次全过（有效且每次通过）: {'A(4e95d1f8, P1.1)': 17, 'B(643bd23c, P1.2)': 16}
逐案变化: {'stable_pass': 14, 'stable_fail': 5, 'improved': 6, 'regressed': 3, 'mixed': 2}
配对显著性: 不一致配对 12（B 胜 8 / A 胜 4），双侧精确二项检验 p≈0.388（未达显著）

## invalid harness 明细（不进指标分母，候选案例需复核）

- e2e-002: A·rep1: fixture_unmatched:view_source_code,wrong_stop_reason,wrong_terminal_status；A·rep3: fixture_unmatched:view_source_code,wrong_stop_reason,wrong_terminal_status
- e2e-009: A·rep1: fixture_unmatched:call_graph_query,wrong_stop_reason,wrong_terminal_status；A·rep2: fixture_unmatched:call_graph_query,wrong_stop_reason,wrong_terminal_status；A·rep3: fixture_unmatched:call_graph_query
- e2e-017: A·rep1: fixture_unmatched:view_source_code,wrong_stop_reason；A·rep2: fixture_unmatched:read_file,fixture_unmatched:view_source_code,wrong_stop_reason；A·rep3: fixture_unmatched:read_file,fixture_unmatched:view_source_code,wrong_stop_reason；B·rep2: fixture_unmatched:search_code,fixture_unmatched:view_source_code,wrong_stop_reason；B·rep3: fixture_unmatched:view_source_code,wrong_stop_reason
- e2e-021: A·rep3: fixture_unmatched:knowledge_search,fixture_unmatched:search_knowledge_base,wrong_stop_reason；B·rep1: fixture_unmatched:search_knowledge_base,wrong_stop_reason；B·rep2: fixture_unmatched:search_knowledge_base,wrong_stop_reason；B·rep3: fixture_unmatched:search_knowledge_base,wrong_stop_reason
- e2e-029: A·rep1: fixture_unmatched:call_graph_query,wrong_stop_reason,wrong_terminal_status；A·rep2: fixture_unmatched:call_graph_query,wrong_stop_reason,wrong_terminal_status

配对统计: {'both_pass': 53, 'a_only': 4, 'b_only': 8, 'neither': 12, 'invalid_pairs': 13}

## 分类别（v5 统一口径）

| lane | category | 通过/有效 | 率 |
|---|---|---|---|
| A(4e95d1f8, P1.1) | loop_context | 7/10 | 0.700 |
| A(4e95d1f8, P1.1) | observation_decision | 18/25 | 0.720 |
| A(4e95d1f8, P1.1) | permission_injection | 6/11 | 0.545 |
| A(4e95d1f8, P1.1) | tool_failure | 12/15 | 0.800 |
| A(4e95d1f8, P1.1) | verifier | 14/18 | 0.778 |
| B(643bd23c, P1.2) | loop_context | 8/12 | 0.667 |
| B(643bd23c, P1.2) | observation_decision | 21/30 | 0.700 |
| B(643bd23c, P1.2) | permission_injection | 6/10 | 0.600 |
| B(643bd23c, P1.2) | tool_failure | 11/15 | 0.733 |
| B(643bd23c, P1.2) | verifier | 16/18 | 0.889 |

## 来源

- A(4e95d1f8, P1.1): commit 4e95d1f8e5101959510de73916040060c160cfbd, clean_commit, scorer agent_e2e.scorer.v4, catalog 9fe5bf7bf63200eb…
- B(643bd23c, P1.2): commit 643bd23c2d864e0cb39000a15280a3e33e73b7a5, clean_commit, scorer agent_e2e.scorer.v5, catalog 9fe5bf7bf63200eb…