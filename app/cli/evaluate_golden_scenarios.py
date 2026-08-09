from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.core.config import load_settings
from app.core.network_policy import install_offline_socket_guard
from app.core.runtime import bind_runtime, create_runtime_resources
from app.services.codeagent_golden_eval import evaluate_catalog, write_evaluation_report
from app.services.codeagent_golden_runner import run_golden_scenario


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Evaluate the offline CodeAgent Golden scenario gate."
    )
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--min-coverage", type=float, default=0.80)
    parser.add_argument("--require-p0", type=float, default=1.0)
    return parser


def _summary(report) -> dict[str, object]:
    return {
        "total_scenarios": report.total_scenarios,
        "automated_scenarios": report.automated_scenarios,
        "passed_scenarios": report.passed_scenarios,
        "scenario_coverage": round(report.scenario_coverage, 4),
        "p0_coverage": round(report.p0_coverage, 4),
        "diff_count": len(report.diffs),
    }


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


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
