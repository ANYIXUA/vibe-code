from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.core.config import Settings
from app.services.commercial_readiness import DEFAULT_PILOT_READINESS_GATE_PATH
from app.services.pilot_delivery_report import (
    build_pilot_delivery_report,
    render_delivery_report_markdown,
)


# 解析命令行参数，用于根据现有评估证据生成交付报告。
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate CodeAgent pilot delivery report.")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_PILOT_READINESS_GATE_PATH),
        help="Path to pilot readiness gate config JSON.",
    )
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    parser.add_argument("--markdown", action="store_true", help="Render the report as Markdown.")
    parser.add_argument("--output", help="Optional output path. Stdout is used when omitted.")
    return parser.parse_args()


# 根据当前配置和评估证据生成交付报告，按参数选择输出文件或终端结果。
def main() -> None:
    args = parse_args()
    report = build_pilot_delivery_report(Settings(), gate_path=args.config)
    content = (
        render_delivery_report_markdown(report)
        if args.markdown
        else json.dumps(report, ensure_ascii=False, indent=2 if args.pretty else None)
    )

    if args.output:
        Path(args.output).write_text(content + "\n", encoding="utf-8")
        return
    print(content)


if __name__ == "__main__":
    main()
