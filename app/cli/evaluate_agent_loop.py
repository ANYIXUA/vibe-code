"""固定任务与预算的 Agent Loop 评测入口。"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import random
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import sqlalchemy

from app.core.config import Settings
from app.services.codeagent_loop_eval import TOOLS, load_suite, recommend, run_trial, summarize


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=Path("config/agent_loop_eval.json"))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--live", action="store_true", help="Call the configured provider; default is offline control replay.")
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    suite = load_suite(args.suite)
    settings = Settings() if args.live else Settings(_env_file=None)
    if args.live and not settings.model_has_api_key:
        parser.error("Live evaluation requires configured model credentials.")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if (args.output_dir / "trials.jsonl").exists():
        parser.error("Evaluation output already exists; use a fresh --output-dir.")
    source = hashlib.sha256()
    source_paths = sorted([path for path in Path("app").rglob("*") if path.suffix in {".py", ".md"}]
                          + [Path("config/rbac_policy.json"), Path("opencode.json")])
    for path in source_paths:
        source.update(path.as_posix().encode() + path.read_bytes())
    manifest = {"started_at": datetime.now(timezone.utc).isoformat(),
        "mode": "live" if args.live else "offline_control", "model": suite.model,
        "code_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "source_sha256": source.hexdigest(), "suite_sha256": hashlib.sha256(args.suite.read_bytes()).hexdigest(),
        "python": platform.python_version(), "platform": platform.platform(),
        "sqlalchemy": sqlalchemy.__version__, "model_host": urlparse(settings.active_model_base_url).hostname,
        "temperature": 0, "seed": suite.seed, "enable_thinking": False, "parallel_tool_calls": False, "provider_retries": 0,
        "max_output_tokens": 1024, "context_budget_tokens": 8000, "model_timeout_seconds": 30,
        "concurrency": 1, "storage": "fresh SQLite per trial", "memory": "cold; extraction included in usage",
        "tool_data": "fixed suite fixtures; no external tools/RAG", "tools": sorted(TOOLS),
        "latency_scope": "Runtime start to terminal, including LLM/tools/checkpoints/restart; excluding schema setup/queue/UI",
        "restart_scope": "close committed iterator and reconstruct AgentRuntime in same process; SQLite checkpoint reload",
        "token_cost_unit": "provider tokens per task, not currency or character estimates",
        "verifier": "Exact typed conclusion fields plus actual evidence/source contract; fenced JSON answers",
        "p95_method": "nearest-rank over all tasks including failures", "repeats": args.repeats,
        "profiles": [profile.model_dump() for profile in suite.profiles]}
    (args.output_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    jobs = [(case, profile, repeat) for repeat in range(args.repeats) for case in suite.cases for profile in suite.profiles]
    random.Random(suite.seed).shuffle(jobs)
    rows = []
    with (args.output_dir / "trials.jsonl").open("x", encoding="utf-8") as stream:
        for i, (case, profile, repeat) in enumerate(jobs, 1):
            row = run_trial(suite, case, profile, settings, args.output_dir / f"trial-{i}.db", live=args.live)
            row["repeat"] = repeat + 1
            rows.append(row)
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            stream.flush()
            print(f"{i}/{len(jobs)} {case.id}/{profile.name}: success={row['success']} turns={row['turns']} stop={row['stop_reason']}", flush=True)
    pinned = all(row["model_pin_verified"] for row in rows)
    report = {"manifest": manifest, "all": summarize(rows), "model_pin_verified": pinned,
        "by_profile": {profile.name: summarize([row for row in rows if row["profile"] == profile.name]) for profile in suite.profiles},
        "by_category": {category: {profile.name: summarize([row for row in rows if row["category"] == category and row["profile"] == profile.name])
            for profile in suite.profiles} for category in sorted({case.category for case in suite.cases})},
        "recommendations": recommend(rows, live=args.live and pinned),
        "limitations": ["Small pilot; per-category samples are insufficient to claim a statistically optimal budget.",
                         "Fixed tool fixtures and SQLite do not measure production retrieval, PostgreSQL, queue or UI performance.",
                         "Provider caching and serving load may vary despite fixed client conditions; inspect recorded cache/model metadata."]}
    (args.output_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# Agent Loop 评测", "", f"模式：{manifest['mode']}；模型：{suite.model}；重复：{args.repeats}", "",
             "Token Cost = provider tokens/task；未知用量记为 null。P95 包含失败任务；小样本仅供探索。", "",
             "| 类型 | 预算 | 成功/总数 | Success Rate | Avg Turns | P95 秒 | Token Cost | Hard Limit Hit Rate |", "|---|---|---|---|---|---|---|---|"]
    for category, scores in [("all", report["by_profile"]), *report["by_category"].items()]:
        for name, score in scores.items():
            tokens = "unknown" if score["avg_total_tokens"] is None else f"{score['avg_total_tokens']:.1f}"
            lines.append(f"| {category} | {name} | {score['successes']}/{score['n']} | {score['success_rate']:.1%} | {score['avg_turns']:.2f} | {score['p95_latency_seconds']:.3f} | {tokens} | {score['hard_limit_hit_rate']:.1%} |")
    lines.extend(["", "按类型建议（最高完成率下，优先减少硬上限触发，再比较 Token 和 P95；保留 Pareto 候选）：", "", json.dumps(report["recommendations"], ensure_ascii=False, indent=2), "", *report["limitations"]])
    (args.output_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Report: {args.output_dir / 'report.md'}", flush=True)


if __name__ == "__main__":
    main()
