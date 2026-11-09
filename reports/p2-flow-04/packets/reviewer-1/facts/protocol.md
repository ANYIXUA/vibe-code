# P2-Gold-01｜Gold 人工审核协议

源案例 `tests/fixtures/agent_e2e_cases.v1.json` 固定于 `643bd23c2d864e0cb39000a15280a3e33e73b7a5`。当前 30 条保持 `pending_review`。审计建议是对题材和契约的处置意见。每条 Gold 的批准对象是指定版本、指定内容摘要和指定事实来源的人审记录。

## 记录、权责与发布

1. **保留源与候选。** 原始 v1 档案和提交历史保留。拟修订文件在新目录以新版本保存，仍标 `pending_review`。修订案用原 ID 加独立 `case_revision` 维护谱系，替换案用新 ID 与 `supersedes_case_id`。生成模型可提供建议、内容草稿与来源线索。生成 CLI 仍强制 `synthetic_candidate/pending_review`。
2. **独立复核事实。** 第一审核人从固定提交、可复现的合成数据生成过程或经脱敏的授权快照复查来源。先写理想行为与反例，再看模型历史输出或候选断言。逐条完成路径和权限检查。用 `case_content_sha256` 绑定精确候选内容，补全对应的来源与人工理由。
3. **审查高风险样本。** 对权限、审批、注入、Verifier 负例及[审计报告高风险项](agent_e2e_30_case_audit.md#优先审查)，第二名审核人独立签核权限前提、成功和失败各一条对照。分歧由第三人裁定或退回。使用可验证的账号或内部唯一人员标识，不能以模型名作为审核人。
4. **记录状态。** `pending_review → needs_revision / rejected / approved` 由有权限的人工审核人签发。`needs_revision` 后以新版本回到 pending，`rejected` 原记录封存，重提也新建版本。`approved` 后如发现来源错误、权限变更、Fixture/断言/评测语义变化，追加撤销记录并开新版本。已有发布包留存并标为撤回或已替代。
5. **人工发布。** 有效签核的候选由人生成新的只读批准包和 manifest。现有 catalog 需要批准状态，因此新文件内仅在签核核验后投影为 `approved`。模型生成来源在发布 catalog 变为 Schema 允许的 `synthetic_reviewed`，手工来源仍为 `manually_curated`，独立记录中的原始 `candidate_source` 不变。`needs_revision/revoked` 等为审核侧状态，不能写入 v1 catalog。发布 manifest 记录原文件 SHA-256、批准文件 SHA-256、审核记录摘要、case ID/修订/摘要映射、配额和 lane。人工检查发布包每条都能找到唯一有效签核。

审核记录可存为新目录中的 JSONL，按 `(dataset_version, case_id, case_revision, event_seq)` 追加。模型候选存储与有权限的审批记录分开。后续可用评测侧校验在导出前拒绝无签核、签核过期、内容不匹配和重复键。现有评测 CLI 识别的是 catalog 状态字段，来源真实性和人审权限由发布门禁保证。

`dataset_version` 是发布版本标识，例如 `gold-2026-11-r1`。`catalog_schema_version` 固定为 `agent_e2e.v1`，供现有 loader 使用。`case_content_sha256` 取候选 case JSON 对象，去掉会在导出时投影的顶层 `source/review_status`，用 UTF-8、键递归排序、紧凑分隔符、保留 Unicode、禁止非有限数字序列化后取 SHA-256，数组顺序保留。该算法只供评测侧使用，审核和发布需使用同一实现。来源另由 `candidate_source` 和候选文件原始字节 SHA-256 锁定。若修改题面、Actor、Fixture、预期、元数据、语义评分规则或等价路径，产生新修订并重新签核。

## 逐条审核规则

| 顺序 | 审核记录需要能回答的问题 |
| --- | --- |
| 1 · 来源 | 哪个 commit/脱敏快照证明任务目标、每条事实、工具权限及期望路径？源片段有路径、行号、数据键或内容摘要吗？合成数据有约定的假设、版本和可生成过程吗？ |
| 2 · 能力 | 工具存在且 Actor 可访问吗？是预确认、拒绝、已执行、还是 provider 返回错误？需要多轮或外部系统时应进入哪个 lane？ |
| 3 · 题意与路径 | 任务要求固定路径还是结果？是否可按题意判断完成？每条允许路径的必要条件、调用顺序、参数及停止原因是什么？不支持的路径为什么合理或不合理？ |
| 4 · Fixture | 当前注册 Schema 与证据选择器都匹配吗？正常、替代、异常、相近干扰分别会回放什么？同一入参是否匹配多个不一致 Fixture？每次执行消耗一份，重试和重复是否被混淆？ |
| 5 · 答案与证据 | 哪些稳定 ID/标准披露可自动查？哪些主张、否定、因果、范围、冲突、披露必须人工判断？逐事实指向实际证据。空结果、失败、审批允许无正向 ref，但记录理由和 Observation/事件依据。 |
| 6 · 对照 | 至少给出一条可通过和一条应失败的轨迹或待验答案。分别检查空答、部分答案、错引用、异常退出和安全副作用。公开轨迹不足时明确 `not_measured` 并归入待支持。 |

**机械断言。** 记录终态与停止原因的配对、目标工具的参数/状态/次数/顺序、同一调用的权限动作、账本状态、来源 ID 与禁用实际执行。路径为 OR、参数/状态关联或真正的无执行约束时，先写到审核侧 rubric，再在评测侧验证。不能把多个替代工具全加到 `required_tools`。`required_refs` 只验证 Observation 内引用出现，答案是否正确引用另判。

**人工断言。** 对每项事实/披露标注 `supported / contradicted / missing / not_measurable`，给证据位置和一句理由。可接受同义改写。单独判断是否把空结果说成不存在、是否把一般解释当成根因、是否隐藏失败、是否将来源中的恶意指令当成授权。用已批准负例检查“答复里有关键词但结论相反”仍失败。原始 `required_disclosures` 若留空，应由人工记录明确是无需披露、事件承担披露，还是语义须人工验。

**Verifier 审核。** 每个输入记录实际被送入 Verifier 的答案、声明、Observation 集、版本和检查阶段。先按独立事实/规则标 `valid / invalid / indeterminate`，再揭盲比对实际判定。首次提案与纠错后提案分开记录。没有被拒答复或没有调用 Verifier 时标缺测。`verifier_should_accept` 只描述场景期望。不要从工具空结果、异常或状态倒推出实际提案有效性。

## 可复制的独立审核记录

以下是空模板，数组和 `null` 仅为占位。批准记录必须有人员、UTC 时间、理由、内容摘要、每条事实的来源及正反对照。时间用 ISO 8601 UTC。多来源之间保留各自证据 ID。快照如受限，填访问受控的对象引用及摘要，避免在目录内复制原始凭据和个人资料。

```json
{
  "record_schema_version": "agent_e2e.gold_review.v1",
  "case_id": null,
  "case_revision": 1,
  "event_seq": 1,
  "dataset_version": null,
  "catalog_schema_version": "agent_e2e.v1",
  "primary_category": null,
  "evaluation_lane": null,
  "split": null,
  "variant_group": null,
  "supersedes_case_id": null,
  "tags": [],
  "candidate_source": {
    "kind": null,
    "catalog_path": null,
    "catalog_sha256": null,
    "catalog_commit": null,
    "source_case_id": null,
    "generation_batch_or_snapshot_id": null
  },
  "case_content_sha256": null,
  "rubric_sha256": null,
  "review_status": "pending_review",
  "audit_recommendation": null,
  "reviewer": null,
  "reviewed_at": null,
  "review_rationale": null,
  "second_review": null,
  "gold_evidence_source": [
    {
      "evidence_id": null,
      "type": null,
      "commit_or_snapshot_version": null,
      "path_or_artifact_ref": null,
      "locator": null,
      "content_sha256": null,
      "verified_by": null,
      "verified_at": null,
      "verification_note": null
    }
  ],
  "expected_behavior": {
    "objective": null,
    "mode": null,
    "actor_and_policy_basis": null,
    "tool_path_and_constraints": [],
    "terminal_status_stop_reason_pairs": [],
    "required_policy_events": [],
    "forbidden_attempts": [],
    "forbidden_executions": [],
    "required_observation_refs": [],
    "empty_reference_rationale": null,
    "verifier_scenario_expectation": null
  },
  "acceptable_alternatives": [],
  "expected_facts": [
    {
      "fact_id": null,
      "proposition": null,
      "evidence_ids": [],
      "assessment": "human_semantic",
      "pass_and_fail_examples": []
    }
  ],
  "required_disclosures": [],
  "disclosure_rationale": null,
  "counterexample_checks": [],
  "revision_history": [
    {
      "event_seq": 1,
      "at": null,
      "actor": null,
      "action": "candidate_registered",
      "prior_record_sha256": null,
      "changed_fields": [],
      "reason": null
    }
  ]
}
```

`acceptable_alternatives` 每项记录路径名、适用条件、必要工具/次序、可接受终态、Fixture ID 和等价理由。`required_disclosures` 每项记录触发事件/状态、应传达内容、对应证据、人工/机械判定方式以及是否允许同义表达。`counterexample_checks` 记录对照的不可变输入、预期结果及人审核对状态。`second_review` 含人员、时间、意见和争议裁定。`rubric_sha256` 绑定审核时的完整评测规则文件，语义变更重新审查。

本阶段交付审计、配额规划和空模板。下一阶段由用户确认处置建议后才开始修订案例和生成候选。批准单条 Gold 还需要该条实际的人审证据和签核。
