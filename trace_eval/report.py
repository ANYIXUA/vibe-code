"""Score independently reviewed runs and compare matched cases."""

from collections import Counter

from .diagnosis import CAUSES, diagnose
from .traces import CONFIG_KEYS, identifier, normalize


def indexed(rows, key):
    result = {}
    for row in rows:
        item_id = identifier(row.get(key), key)
        if item_id in result:
            raise ValueError(f"{key} 重复：{item_id}")
        result[item_id] = row
    return result


def fraction(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator}


def summarize(tasks):
    reviewed = [task for task in tasks if task["goal_met"] is not None]
    labeled = [task for task in tasks if task["expected_cause"] is not None]
    failed = [task for task in tasks if task["outcome"] in {"failed", "business_failed", "partial"}]
    confusion = Counter((task["expected_cause"], task["cause"]) for task in labeled)
    causes = Counter(task["cause"] for task in failed)
    return {
        "total": len(tasks), "outcomes": dict(sorted(Counter(task["outcome"] for task in tasks).items())),
        "causes": dict(sorted(causes.items())),
        "known_failure_cause": fraction(sum(task["cause"] != "unknown" for task in failed), len(failed)),
        "goal_met": fraction(sum(task["goal_met"] for task in reviewed), len(reviewed)),
        "attribution_accuracy": fraction(sum(task["cause"] == task["expected_cause"] for task in labeled), len(labeled)),
        "confusion": [{"reference": ref, "predicted": actual, "count": count}
                      for (ref, actual), count in sorted(confusion.items())],
        "needs_evidence": [task["task_id"] for task in failed if task["cause"] == "unknown"],
    }


def compare_runs(tasks, baseline, candidate):
    if baseline == candidate:
        raise ValueError("比较需要两个不同的版本")
    groups = {}
    for variant in (baseline, candidate):
        runs = {}
        for task in tasks:
            if task["variant"] == variant:
                key = (task["case_id"], task["repeat"])
                if key in runs:
                    raise ValueError(f"版本 {variant} 案例 {key[0]} 的重复编号冲突，请为每次运行标注 repeat")
                runs[key] = task
        if not runs:
            raise ValueError(f"没有版本 {variant} 的轨迹")
        groups[variant] = runs
    left, right = groups[baseline], groups[candidate]
    common = left.keys() & right.keys()
    shared = sorted(key for key in common
                    if (left[key]["source"] == "synthetic") == (right[key]["source"] == "synthetic"))
    pairs = []
    for key in shared:
        before, after = left[key], right[key]
        pairs.append({
            "case_id": key[0], "repeat": key[1], "before_task": before["task_id"], "after_task": after["task_id"],
            "before_cause": before["cause"], "after_cause": after["cause"],
            "before_goal": before["goal_met"], "after_goal": after["goal_met"],
        })
    changed, unverified = [], []
    for dim in CONFIG_KEYS:
        values = [(left[key]["config"].get(dim), right[key]["config"].get(dim)) for key in shared]
        if not values or any(a is None or b is None for a, b in values):
            unverified.append(dim)
        if any(a is not None and b is not None and a != b for a, b in values):
            changed.append(dim)
    return {
        "baseline": baseline, "candidate": candidate, "paired": len(shared),
        "baseline_only": len(left) - len(shared), "candidate_only": len(right) - len(shared),
        "unpaired_baseline": [left[key]["task_id"] for key in sorted(left.keys() - set(shared))],
        "unpaired_candidate": [right[key]["task_id"] for key in sorted(right.keys() - set(shared))],
        "source_mismatch_count": len(common) - len(shared),
        "jointly_reviewed": sum(p["before_goal"] is not None and p["after_goal"] is not None for p in pairs),
        "goal_improved": sum(p["before_goal"] is False and p["after_goal"] is True for p in pairs),
        "goal_regressed": sum(p["before_goal"] is True and p["after_goal"] is False for p in pairs),
        "changed_dimensions": changed, "unverified_dimensions": unverified,
        "pairs": pairs,
    }


def build_report(records, cases=(), reviews=(), compare=None):
    cases = indexed(cases, "case_id")
    reviews = indexed(reviews, "task_id")
    for case in cases.values():
        if "allowed_tools" in case:
            allowed = case["allowed_tools"]
            if not isinstance(allowed, list):
                raise ValueError("allowed_tools 必须为工具名数组")
            for tool in allowed:
                identifier(tool, "allowed_tools")
    for review in reviews.values():
        if "goal_met" in review and not isinstance(review["goal_met"], bool):
            raise ValueError("goal_met 必须为布尔值，未复核时省略")
        if "expected_cause" in review and (not isinstance(review["expected_cause"], str) or review["expected_cause"] not in CAUSES):
            raise ValueError("参考根因 expected_cause 无效")
    tasks, seen, variants = [], set(), {}
    for row in records:
        trace = normalize(row)
        task_id = trace["task"]["task_id"]
        if task_id in seen:
            raise ValueError(f"同一任务重复计入：{task_id}")
        seen.add(task_id)
        review = reviews.get(task_id, {})
        allowed = cases.get(trace["case_id"], {}).get("allowed_tools")
        task = diagnose(trace, allowed, review.get("goal_met"))
        task["expected_cause"] = review.get("expected_cause")
        tasks.append(task)
        config = variants.setdefault(task["variant"], {})
        for key, value in task["config"].items():
            if key in config and config[key] != value:
                raise ValueError(f"版本 {task['variant']} 的 {key} 标注冲突")
            config[key] = value
    if not tasks:
        raise ValueError("没有可评测的轨迹")
    summary = summarize(tasks)
    result = {
        "schema_version": 1, "tasks": tasks, "summary": summary,
        "variants": {name: {"config": config, "summary": summarize([t for t in tasks if t["variant"] == name])}
                     for name, config in variants.items()},
        "sources": {source: summarize([t for t in tasks if t["source"] == source])
                    for source in sorted({t["source"] for t in tasks})},
        "feedback": {cause: {"area": CAUSES[cause][1], "experiment": CAUSES[cause][2]}
                     for cause in summary["causes"]},
        "unmatched_reviews": sorted(reviews.keys() - seen),
    }
    if compare:
        result["comparison"] = compare_runs(tasks, *compare)
    return result


OUTCOMES = {"completed": "运行已完成", "failed": "技术失败", "paused": "等待处理", "partial": "部分交付",
            "business_failed": "业务未达标", "cancelled": "已取消", "in_progress": "执行中"}


def ratio_text(metric):
    return f"{metric['numerator']}/{metric['denominator']}" if metric["denominator"] else "无可计分样本（0/0）"


def evidence_text(item):
    parts = [f"#{item['sequence']} {item['event']}", f"{item['field']}={item['value']}"]
    for key in ("stage", "tool", "tool_call_id"):
        if key in item and key != item["field"]:
            parts.append(str(item[key]))
    if "turn" in item:
        parts.append(f"第 {item['turn']} 轮")
    if "allowed_tools" in item:
        parts.append("案例允许 " + ("、".join(item["allowed_tools"]) or "零次工具请求"))
    return " · ".join(parts)


def markdown(report):
    summary = report["summary"]
    sources = {"synthetic": "合成案例", "task_api": "任务 API 采集", "imported": "手工导入"}
    provenance = "、".join(f"{sources[key]} {row['total']} 次" for key, row in report["sources"].items())
    lines = ["# CodeAgent 任务轨迹评测", "", f"数据来源为{provenance}。"]
    if "synthetic" in report["sources"]:
        lines.append("合成案例及其参考标注用于验证评测方法，线上表现需要使用真实任务单独测量。")
    lines += ["", f"共 {summary['total']} 次运行。业务达成（已标注）{ratio_text(summary['goal_met'])}，"
             f"归因与参考标注相符 {ratio_text(summary['attribution_accuracy'])}，"
             f"失败或部分交付中可定位原因 {ratio_text(summary['known_failure_cause'])}。", "",
             "、".join(f"{OUTCOMES[key]} {value}" for key, value in summary["outcomes"].items()) + "。", "",
             "## 单次任务", "", "| 案例 / 版本 | 任务 | 结局 | 诊断 | 证据位置 |",
             "| --- | --- | --- | --- | --- |"]
    for task in report["tasks"]:
        ev = task["evidence"]
        pointer = evidence_text(ev) if ev else ("需补证" if task["cause"] == "unknown" else "—")
        lines.append(f"| {task['case_id']} / {task['variant']} | {task['task_id']} | {OUTCOMES[task['outcome']]} | "
                     f"{CAUSES[task['cause']][0]} | {pointer} |")
    lines += ["", "## 改进实验", ""]
    for cause, count in summary["causes"].items():
        title, area, action = CAUSES[cause]
        lines.append(f"- **{title}（{count} 次，{area}）**　{action}")
    if not summary["causes"]:
        lines.append("本批没有观察到需要归因的失败或部分交付。")
    lines += ["", "## 实验配置", "", "| 版本 | Prompt | 工具 | 编排 | 模型 |",
              "| --- | --- | --- | --- | --- |"]
    for name, data in report["variants"].items():
        lines.append("| " + " | ".join([name, *(data["config"].get(key, "未标注") for key in CONFIG_KEYS)]) + " |")
    if "comparison" in report:
        comp = report["comparison"]
        lines += ["", "## 配对比较", "",
                  f"{comp['baseline']} → {comp['candidate']}，同案例同重复编号配对 {comp['paired']} 组。"
                  f"仅基线 {comp['baseline_only']} 组，仅候选 {comp['candidate_only']} 组。"
                  f"两边均已复核 {comp['jointly_reviewed']} 组，业务改善 {comp['goal_improved']} 组，退化 {comp['goal_regressed']} 组。",
                  f"因合成与实际来源不同而排除 {comp['source_mismatch_count']} 组。",
                  "", "已标注的配置变化为 " + ("、".join(comp["changed_dimensions"]) or "无") +
                  "。缺少完整标注的维度为 " + ("、".join(comp["unverified_dimensions"]) or "无") + "。",
                  "", "| 案例 / 重复 | 基线任务及归因 | 候选任务及归因 |", "| --- | --- | --- |"]
        for p in comp["pairs"]:
            lines.append(f"| {p['case_id']} / {p['repeat']} | {p['before_task']} · {CAUSES[p['before_cause']][0]} | "
                         f"{p['after_task']} · {CAUSES[p['after_cause']][0]} |")
    lines += ["", "## 轨迹索引", "", "JSON 报告的 timeline 保留每个已采集事件。本节列出异常信号与序号缺口。", ""]
    for task in report["tasks"]:
        if task["signals"] or task["gaps"]:
            lines.append(f"- **{task['task_id']}**　" + " / ".join(evidence_text(item) for item in task["signals"]))
            if task["gaps"]:
                lines.append("  缺少事件序号 " + "、".join(f"{a}–{b}" for a, b in task["gaps"]) + "。")
    if report["unmatched_reviews"]:
        lines += ["", f"有 {len(report['unmatched_reviews'])} 条复核记录未匹配本批任务，未纳入分母。"]
    return "\n".join(lines) + "\n"
