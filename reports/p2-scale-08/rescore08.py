"""Independent Development scoring and evidence reconciliation. No provider calls."""
from collections import Counter
import json

from scale08 import FREEZE, HERE, ONLINE, PHASE, RUNS, cases_and_rules, digest, file_hash, read, score_raw, verify_freeze
import analysis as audit

# The immutable Scale-07 analysis helper renders trace links relative to HERE.
audit.HERE = HERE


def rescore_partial(directory, cases, rules, manifest):
    rows = []
    by_case = {}
    for path in sorted((directory / "http").glob("exchange-*.json")):
        record = read(path)
        audit.verify_http_exchange(read(directory / "http-starts" / path.name), record, manifest["model_config"])
        by_case.setdefault(record["case_id"], []).append(record)
    for index, case in enumerate(cases, 1):
        name = f"{index:03}.json"
        trace_path = directory / "traces" / name
        online_path = directory / "scores" / name
        if not trace_path.is_file():
            continue
        raw = read(trace_path)
        http = by_case.get(case.id, [])
        events = [read(path) for path in sorted((directory / "events" / f"{index:03}").glob("*.json"))]
        audit.verify_case_trace(case.id, raw, events, http)
        fresh = score_raw(case, rules[case.id], raw, http)
        comparable = json.loads(json.dumps(fresh, allow_nan=False))
        rows.append({"case_id": case.id, "trace": audit.reference(trace_path), "offline_score": fresh,
                     "online_score_present": online_path.is_file(),
                     "matches_online": read(online_path) == comparable if online_path.is_file() else None})
    unsettled = [read(path) for path in (directory / "http-starts").glob("exchange-*.json")
                 if not (directory / "http" / path.name).is_file()]
    return {"run": directory.name, "completed_trace_count": len(rows),
            "online_offline_agreement": audit.ratio(sum(r["matches_online"] is True for r in rows),
                                                    sum(r["online_score_present"] for r in rows)),
            "diagnostic_outcomes": dict(Counter(r["offline_score"]["outcome"] for r in rows)),
            "http_records": sum(map(len, by_case.values())), "unsettled_requests": len(unsettled),
            "unsettled_reserve_cny": sum(r["reserved_cny"] for r in unsettled),
            "cases": rows}


def offline_summary():
    acceptance = read(PHASE / "acceptance.json")
    return (
        "\n## 离线放行\n\n"
        f"定向 pytest {acceptance['pytest_passed']} 项通过。Fixture 静态预检覆盖 "
        f"{acceptance['fixture_paths']}/{acceptance['fixture_paths']} 条必需路径。"
        "原中止档 `dev-s01-001` 复评分为 `Fail`，保留两条参数不匹配。"
        "历史往返覆盖 Scale-05 160/160 和 Scale-06 159/160。Scale-06 的 `dev-s02-067` 缺少终态轨迹，"
        "该案例的历史覆盖来自 Scale-05 原档。\n\n"
        "离线重放观测到实体提取 5 秒子时限，Agent 决策与 HTTP 上限均为 40 秒，案例 Runtime 与外层 HTTP 准入预算为 90 秒。"
        "运行时取嵌套截止时间的最早值。进程级无独立墙钟上限。"
        " [验收](offline/acceptance.json) · [历史往返](offline/historical-roundtrips.json) · [传播证据](offline/nested-timeout-probe.json)\n"
    )


def main():
    manifest = verify_freeze()
    cases, rules = cases_and_rules()
    freeze_sha = file_hash(FREEZE / "SHA256SUMS")
    output = HERE / "offline-rescore"
    output.mkdir(exist_ok=False)
    issues, audits, partials = [], [], []
    for run in RUNS:
        directory = ONLINE / run
        summary_path = directory / "summary.json"
        if not summary_path.is_file() or read(summary_path).get("status") != "complete":
            issues.append({"run": run, "status": "incomplete" if directory.exists() else "not_run",
                           "stop": read(summary_path).get("stop") if summary_path.is_file() else None})
            if directory.exists():
                try:
                    result = rescore_partial(directory, cases, rules, manifest)
                    audit.write_json(output / f"{run}-partial.json", result)
                    partials.append(result)
                except (KeyError, OSError, TypeError, ValueError) as exc:
                    issues.append({"run": run, "partial_evidence_error": str(exc)})
            continue
        try:
            result = audit.audit_run(directory, cases, rules, manifest, score_raw, freeze_sha)
            report, _, _, registration, _ = result
            audit.require(registration["effective_config_sha256"] == digest(manifest["effective_config"]),
                          "run effective configuration differs from freeze")
            audit.write_json(output / f"{run}.json", report)
            audits.append(result)
            if report["discrepancy_count"]:
                issues.append({"run": run, "case_discrepancies": report["discrepancy_count"]})
        except (KeyError, OSError, TypeError, ValueError) as exc:
            issues.append({"run": run, "evidence_error": str(exc)})

    if len(audits) == 2:
        first, second = audits
        if first[2] & second[2]:
            issues.append({"cross_run_request_id_overlap": sorted(first[2] & second[2])})
        if audit.timestamp(first[4]["finished_at_utc"]) > audit.timestamp(second[3]["started_at_utc"]):
            issues.append({"cross_run_chronology": "run-02 started before run-01 finished"})
        if (first[3]["budget_already_reserved_cny"] != 0
                or not audit.close_amount(first[4]["budget_guard_cumulative_cny"], second[3]["budget_already_reserved_cny"])
                or first[3]["billing_cap_cny"] != second[3]["billing_cap_cny"]):
            issues.append({"cross_run_budget": "budget failed to carry forward"})
    if verify_freeze() != manifest or file_hash(FREEZE / "SHA256SUMS") != freeze_sha:
        issues.append({"freeze": "changed during offline rescoring"})
    reports = [result[0] for result in audits]
    planned = 2 * len(cases)
    reconciled = sum(row["reconciled_cases"] for row in reports)
    audit.write_json(output / "summary.json", {
        "status": "all_match" if not issues else "baseline_withheld", "planned_cases": planned,
        "reconciled_complete_run_cases": reconciled, "model_api_requests": 0, "issues": issues,
        "freeze_sha256": freeze_sha, "metrics": {row["run"]: row["metrics"] for row in reports},
        "partial_runs": [{k: v for k, v in row.items() if k != "cases"} for row in partials],
    })
    if issues:
        observed = 0
        lines = []
        for run in RUNS:
            path = ONLINE / run / "summary.json"
            evidence = read(path) if path.is_file() else {}
            count = sum(evidence.get("outcomes", {}).values())
            observed += count
            lines.append(f"- {run} {count}/{len(cases)} 个终态合同评分。状态 `{evidence.get('status', 'not_run')}`。"
                         f"停止原因 `{evidence.get('stop')}`。API 记录 {evidence.get('api_requests', 0)} 条。"
                         f"本轮估算护栏计入 ¥{evidence.get('budget_guard_consumed_cny', 0):.6f}。")
        report = ("# P2-Scale-08 实验未达成双跑验收\n\n"
                  f"评测流程完成率 {observed}/{planned}（已生成终态合同评分／预注册案例）。\n\n"
                  + "\n".join(lines) + "\n\n"
                  "Development 自动合同通过率及双跑观测波动未发布。"
                  " [独立重评分汇总](offline-rescore/summary.json) · [冻结清单](freeze/freeze-manifest.json)\n\n"
                  "Gold approved=0。正式成功率 `not_measured`。Holdout `not_run`。真实语义准确率 `not_verified`。\n"
                  + offline_summary())
        audit.write(HERE / "最终报告.md", report)
        return 2

    paired = audit.paired_analysis(manifest["planned_case_ids"], audits[0][1], audits[1][1])
    paired["freeze_sha256"] = freeze_sha
    paired["pass_buckets"]["exactly_one_pass"] = paired["pass_buckets"]["only_run_01_pass"] + paired["pass_buckets"]["only_run_02_pass"]
    # The historical renderer enumerates only its four named buckets.
    display_pair = paired | {"pass_buckets": {k: v for k, v in paired["pass_buckets"].items() if k != "exactly_one_pass"}}
    report = audit.final_report(manifest, freeze_sha, reports, display_pair).replace("P2-Scale-07", "P2-Scale-08")
    report = report.replace("## 两轮运行", f"## 两轮运行\n\n评测流程完成率 {planned}/{planned}（终态合同评分）。")
    report = report.replace("(phase-offline/根因与修复报告.md)", "(offline/original-traceback.log)")
    report = report.replace("- 可引用的工程和评测量化措辞见 [简历量化指标](简历量化指标.md)。", "")
    report = report.replace("工具路径比较", f"仅一次 Pass 合计 {paired['pass_buckets']['exactly_one_pass']}/{len(cases)}。\n\n工具路径比较")
    audit.write_json(HERE / "paired-analysis.json", paired)
    audit.write(HERE / "最终报告.md", report + offline_summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
