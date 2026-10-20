from __future__ import annotations

import argparse
import json

from app.core.config import Settings
from app.services.commercial_readiness import (
    DEFAULT_PILOT_READINESS_GATE_PATH,
    evaluate_pilot_readiness,
)


# 解析命令行参数，用于根据当前准入规则评估部署准备状态。
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate CodeAgent controlled pilot readiness.")
    parser.add_argument("--gate", action="store_true", help="Exit with code 1 when pilot readiness is not met.")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_PILOT_READINESS_GATE_PATH),
        help="Path to pilot readiness gate config JSON.",
    )
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    return parser.parse_args()


# 读取配置，根据当前准入规则评估准备状态，并输出报告及退出码。
def main() -> None:
    args = parse_args()
    report = evaluate_pilot_readiness(Settings(), gate_path=args.config)
    indent = 2 if args.pretty else None
    print(json.dumps(report, ensure_ascii=True, indent=indent))
    if args.gate and report["status"] != "pilot_ready":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
