from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.core.config import load_settings
from app.core.network_policy import install_offline_socket_guard
from app.core.runtime import bind_runtime, create_runtime_resources
from app.services.codeagent_golden_eval import evaluate_catalog, write_evaluation_report
from app.services.codeagent_golden_runner import run_golden_scenario


# 声明命令行参数及门禁选项，用于离线执行 Golden 场景并检查覆盖率和 P0 门禁。
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Evaluate the offline CodeAgent Golden scenario gate."
    )
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--min-coverage", type=float, default=0.80)
    parser.add_argument("--require-p0", type=float, default=1.0)
    return parser


# 提取场景数量、通过数量、覆盖率及差异数量，生成终端摘要。
def _summary(report) -> dict[str, object]:
    return {
        "total_scenarios": report.total_scenarios,
        "automated_scenarios": report.automated_scenarios,
        "passed_scenarios": report.passed_scenarios,
        "scenario_coverage": round(report.scenario_coverage, 4),
        "p0_coverage": round(report.p0_coverage, 4),
        "diff_count": len(report.diffs),
    }


# 解析评估选项，运行场景并写出差异报告，按门禁结果返回退出码。
def run(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    install_offline_socket_guard()
    settings = load_settings()
    settings.validate_runtime_security()
    runtime = create_runtime_resources(settings)
    try:
        with bind_runtime(runtime):
            report = evaluate_catalog(args.catalog, run_golden_scenario)
    finally:
        runtime.close()
    print(json.dumps(_summary(report), ensure_ascii=False, indent=2))

    if not report.meets_gate(
        min_coverage=args.min_coverage,
        required_p0_coverage=args.require_p0,
    ):
        markdown = write_evaluation_report(report, args.output_dir)
        print(markdown, end="")
        return 1

    for filename in ("golden-diff.json", "golden-diff.md"):
        stale_report = args.output_dir / filename
        if stale_report.exists():
            stale_report.unlink()
    print("Golden gate passed.")
    return 0


# 调用统一 Golden 评估入口，并将门禁结果转换为进程退出码。
def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
