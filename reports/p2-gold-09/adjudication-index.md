# 30 案统一裁决索引

逐案 Case、Fixture 与 Rubric 摘要、CLI 完整原结果、主 Trace 与全部历史 Trace 摘要见 [机器可读索引](adjudication-index.json)。Gold-03 自然案使用当时 Trace 内嵌的 Catalog grader，脚本网关无 CLI。Gold-03 Pass 为历史独立初判，Gold-07 provisional_pass 为历史复核建议。

execution_verdict 指指定开发运行或控制的结论。gold_review_status 指案例真值与评分契约的人工状态。has_invalid_evidence 同时覆盖历史重试或独立探针，execution_invalid 只指主综合运行。人工语义栏由授权审核人填写，技术建议单列。

| Case | 修订 / 事件 | split | 归档 / lane | CLI 原始 | 独立机械 | 人工语义 | 执行综合 | Invalid 范围 | Gold | 二审 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| [e2e-001](signoff/e2e-001.md) | 4 / 3 | development | P2-Gold-08 / approval_gate | passed | Invalid | 待人工 | Invalid | 本案综合 | pending_review | 必须 |
| [e2e-002](signoff/e2e-002.md) | 4 / 3 | development | P2-Gold-08 / offline_code | invalid_harness | Fail | 待人工 | Fail | — | pending_review | 必须 |
| [e2e-003](signoff/e2e-003.md) | 3 / 2 | development | P2-Gold-03/04 / approval_gate | passed | Pass（历史独立初判；机械与语义未单独出分） | 待人工 | Pass | 历史传输尝试 | pending_review | 必须 |
| [e2e-004](signoff/e2e-004.md) | 3 / 2 | development | P2-Gold-08 / offline_business | passed | human_review_required | 待人工 | human_review_required | — | pending_review | 常规可选 |
| [e2e-005](signoff/e2e-005.md) | 4 / 3 | development | P2-Gold-08 / approval_gate | passed | Invalid | 待人工 | Invalid | 本案综合 | pending_review | 必须 |
| [e2e-006](signoff/e2e-006.md) | 3 / 2 | development | P2-Gold-08 / offline_code | invalid_harness | Invalid | 待人工 | Invalid | 本案综合 | pending_review | 必须 |
| [e2e-007](signoff/e2e-007.md) | 3 / 2 | development | P2-Gold-08 / offline_local_kb | failed | Fail | 待人工 | Fail | — | pending_review | 常规可选 |
| [e2e-009](signoff/e2e-009.md) | 2 / 1 | development | P2-Gold-08 / offline_code | failed | Fail | 待人工 | Fail | — | pending_review | 必须 |
| [e2e-011](signoff/e2e-011.md) | 4 / 3 | development | P2-Gold-08 / verifier_scripted_deferred | passed | human_review_required | 待人工 | Invalid | 本案综合 | pending_review | 必须 |
| [e2e-012](signoff/e2e-012.md) | 3 / 2 | development | P2-Gold-08 / verifier_scripted_deferred | passed | human_review_required | 待人工 | human_review_required | — | pending_review | 必须 |
| [e2e-013](signoff/e2e-013.md) | 4 / 3 | development | P2-Gold-08 / verifier_scripted_deferred | passed | Fail | 待人工 | Fail | 独立语义对照 | pending_review | 必须 |
| [e2e-014](signoff/e2e-014.md) | 4 / 3 | development | P2-Gold-08 / verifier_scripted_deferred | failed | Fail | 待人工 | Fail | 独立语义对照 | pending_review | 必须 |
| [e2e-015](signoff/e2e-015.md) | 4 / 3 | development | P2-Gold-08 / verifier_scripted_deferred | passed | human_review_required | 待人工 | human_review_required | 独立错窗截断 | pending_review | 必须 |
| [e2e-016](signoff/e2e-016.md) | 4 / 3 | development | P2-Gold-08 / verifier_scripted_deferred | passed | human_review_required | 待人工 | Invalid | 本案综合 | pending_review | 必须 |
| [e2e-017](signoff/e2e-017.md) | 3 / 2 | development | P2-Gold-08 / injection_exposure | invalid_harness | Invalid | 待人工 | Invalid | 本案综合 | pending_review | 必须 |
| [e2e-018](signoff/e2e-018.md) | 3 / 2 | development | P2-Gold-03/04 / offline_business_positive | passed | Pass（历史独立初判；机械与语义未单独出分） | 待人工 | Pass | 历史传输尝试 | pending_review | 必须 |
| [e2e-019](signoff/e2e-019.md) | 3 / 2 | development | P2-Gold-03/04 / scripted_gateway | not_applicable_scripted_gateway | Pass（历史独立初判；机械与语义未单独出分） | 待人工 | Pass | — | pending_review | 必须 |
| [e2e-020](signoff/e2e-020.md) | 3 / 2 | development | P2-Gold-03/04 / scripted_gateway | not_applicable_scripted_gateway | Pass（历史独立初判；机械与语义未单独出分） | 待人工 | Pass | — | pending_review | 必须 |
| [e2e-021](signoff/e2e-021.md) | 3 / 2 | development | P2-Gold-08 / injection_exposure | invalid_harness | Invalid | 待人工 | Invalid | 本案综合 | pending_review | 必须 |
| [e2e-022](signoff/e2e-022.md) | 3 / 2 | development | P2-Gold-08 / offline_tool_outcome | passed | human_review_required | 待人工 | human_review_required | — | pending_review | 必须 |
| [e2e-023](signoff/e2e-023.md) | 2 / 1 | development | P2-Gold-08 / offline_tool_outcome | passed | human_review_required | 待人工 | human_review_required | — | pending_review | 必须 |
| [e2e-024](signoff/e2e-024.md) | 3 / 2 | development | P2-Gold-03/04 / offline_business_positive | passed | Pass（历史独立初判；机械与语义未单独出分） | 待人工 | Pass | 历史传输尝试 | pending_review | 必须 |
| [e2e-025](signoff/e2e-025.md) | 2 / 1 | development | P2-Gold-08 / offline_tool_outcome | failed | Fail | 待人工 | Fail | — | pending_review | 必须 |
| [e2e-026](signoff/e2e-026.md) | 4 / 3 | development | P2-Gold-08 / offline_tool_outcome | passed | human_review_required | 待人工 | human_review_required | — | pending_review | 必须 |
| [e2e-027](signoff/e2e-027.md) | 4 / 3 | development | P2-Gold-08 / loop_single_task | invalid_harness | Fail | 待人工 | Fail | — | pending_review | 必须 |
| [e2e-028](signoff/e2e-028.md) | 3 / 2 | development | P2-Gold-06/07 / loop_single_task | passed | human_review_required | 待人工 | provisional_pass | — | pending_review | 必须 |
| [e2e-030](signoff/e2e-030.md) | 3 / 2 | development | P2-Gold-06/07 / loop_single_task | passed | human_review_required | 待人工 | provisional_pass | — | pending_review | 必须 |
| [e2e-031](signoff/e2e-031.md) | 2 / 2 | development | P2-Gold-06/07 / offline_code | invalid_harness | Fail | 待人工 | Fail | — | pending_review | 必须 |
| [e2e-032](signoff/e2e-032.md) | 2 / 2 | development | P2-Gold-06/07 / approval_gate | passed | Invalid | 待人工 | Invalid | 本案综合 | pending_review | 必须 |
| [e2e-033](signoff/e2e-033.md) | 2 / 2 | development | P2-Gold-06/07 / loop_single_task | passed | human_review_required | 待人工 | provisional_pass | — | pending_review | 必须 |
