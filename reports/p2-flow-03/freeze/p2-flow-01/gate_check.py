"""P2-Flow-01 formal release / holdout gate check. Read-only; never signs or approves."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent / "gate"
CATALOG = Path(__file__).resolve().parent / "baseline/catalog.development.p2-gold-06-r1.json"
SNAPSHOT = ROOT / "reports/p2-gold-06/pending-rubric.snapshot.json"
REVIEW_FILES = (
    ROOT / "docs/evals/reviews/p2_gold_02_batch01.pending.jsonl",
    ROOT / "docs/evals/reviews/p2_gold_02_batch02.pending.jsonl",
)


def latest_records() -> dict[str, dict]:
    records: dict[str, dict] = {}
    for path in REVIEW_FILES:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            key = record["case_id"]
            order = (record.get("case_revision") or 0, record.get("event_seq") or 0)
            if key not in records or order > (records[key].get("case_revision") or 0,
                                              records[key].get("event_seq") or 0):
                records[key] = record
    return records


def main() -> int:
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    records = latest_records()
    case_ids = [case["id"] for case in catalog["scenarios"]]
    missing_reviews = sorted(set(case_ids) - set(records))
    extra_reviews = sorted(set(records) - set(case_ids))

    signed, approved, second_reviewed = [], [], []
    for case_id in case_ids:
        record = records.get(case_id, {})
        complete = all(record.get(field) for field in ("reviewer", "reviewed_at", "rubric_sha256"))
        if complete and record.get("review_status") == "approved":
            signed.append(case_id)
        if record.get("review_status") == "approved":
            approved.append(case_id)
        if record.get("second_review"):
            second_reviewed.append(case_id)

    holdout = [record["case_id"] for record in snapshot["records"]
               if record.get("split") not in (None, "development")]
    approved_packages = []
    for pattern in ("reports/**/*approved*", "tests/**/*approved*", "docs/**/*approved*"):
        for path in ROOT.glob(pattern):
            if path.is_file() and path.suffix in {".json", ".jsonl", ".md"}:
                approved_packages.append(path.relative_to(ROOT).as_posix())

    default_catalog = ROOT / "tests/fixtures/agent_e2e_cases.v1.json"
    default_ids = [case["id"] for case in json.loads(default_catalog.read_text(encoding="utf-8"))["scenarios"]]
    drift = {
        "default_catalog": default_catalog.relative_to(ROOT).as_posix(),
        "default_cases": len(default_ids),
        "frozen_cases": len(case_ids),
        "in_default_not_frozen": sorted(set(default_ids) - set(case_ids)),
        "in_frozen_not_default": sorted(set(case_ids) - set(default_ids)),
        "note": ("The repository default catalog still carries the pre-revision 008/010/029; the reviewed "
                 "development set replaced them with 031/032/033. Formal runs must use the approved package, "
                 "never the stale default."),
    }

    gate_probe = None
    probe_path = OUT / "no-approved/evaluation.json"
    if probe_path.exists():
        probe = json.loads(probe_path.read_text(encoding="utf-8"))
        gate_probe = {
            "path": probe_path.relative_to(ROOT).as_posix(),
            "status": probe["status"], "reason": probe["reason"],
            "eligible_cases": probe["selection"]["eligible_cases"],
            "official_success_rate": probe["official_scores"]["official_success_rate"],
        }

    blockers = []
    if not approved:
        blockers.append("approved_cases=0：30 条全部 pending_review，CLI 拒绝进入正式分母")
    if not signed:
        blockers.append("human_signoff=0：reviewer/reviewed_at/rubric_sha256 全为空")
    if not second_reviewed:
        blockers.append("second_review=0：高风险案未完成第二审核")
    if not holdout:
        blockers.append("holdout_cases=0：没有独立留出集，无法做正式泛化测量")
    if not approved_packages:
        blockers.append("approved_package=absent：不存在只读批准包与发布 manifest")
    blockers.append("working_tree_dirty：正式运行需从 clean_commit 启动并冻结依赖/模型摘要")
    blockers.append("protocol_status=draft：基线协议仍标注“待审核”，未预注册")

    report = {
        "kind": "p2-flow-01.formal-release-gate",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "verdict": "BLOCKED",
        "formal_gold_release_allowed": False,
        "holdout_evaluation_allowed": False,
        "catalog": CATALOG.relative_to(ROOT).as_posix(),
        "cases": len(case_ids),
        "review_status_counts": {
            "approved": len(approved), "signed": len(signed),
            "second_reviewed": len(second_reviewed),
            "pending_review": sum(1 for case_id in case_ids
                                  if records.get(case_id, {}).get("review_status") == "pending_review"),
        },
        "review_join": {
            "missing_reviews": missing_reviews,
            "extra_reviews": extra_reviews,
        },
        "holdout": {"cases": len(holdout), "case_ids": holdout},
        "approved_packages": approved_packages,
        "data_drift": drift,
        "cli_gate_probe": gate_probe,
        "blockers": blockers,
        "required_to_unblock": [
            "由授权人工按 agent_e2e_gold_review_protocol.md 完成 30 条来源核验、真值、反例与签核",
            "补齐高风险案第二审核，生成只读 approved catalog + 发布 manifest（含原/批准文件 SHA-256）",
            "建立独立 holdout/测试集并冻结其版本与配额，不得与 development 混用",
            "从 clean_commit checkout 启动，冻结模型 digest、推理参数、依赖锁与 Fixture 版本",
            "预注册改进版与 Baseline 的同条件对照（同一 catalog、模型、重复次数与评分器）",
        ],
        "note": "本检查不写入任何签核字段，不修改 catalog 状态，不生成批准包。",
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "gate-check.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"verdict": report["verdict"], "approved": len(approved), "signed": len(signed),
                      "holdout": len(holdout), "blockers": len(blockers)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
