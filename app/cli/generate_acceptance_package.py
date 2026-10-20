from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.core.config import Settings
from app.services.commercial_readiness import DEFAULT_PILOT_READINESS_GATE_PATH
from app.services.pilot_acceptance_package import (
    build_pilot_acceptance_package,
    render_acceptance_package_markdown,
)


# 解析命令行参数，用于根据现有准入报告生成验收包。
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate CodeAgent pilot acceptance package.")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_PILOT_READINESS_GATE_PATH),
        help="Path to pilot readiness gate config JSON.",
    )
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    parser.add_argument("--markdown", action="store_true", help="Render the package as Markdown.")
    parser.add_argument("--output", help="Optional output path. Stdout is used when omitted.")
    return parser.parse_args()


# 根据当前配置和准入报告生成验收包，按参数选择输出文件或终端结果。
def main() -> None:
    args = parse_args()
    package = build_pilot_acceptance_package(Settings(), gate_path=args.config)
    content = (
        render_acceptance_package_markdown(package)
        if args.markdown
        else json.dumps(package, ensure_ascii=False, indent=2 if args.pretty else None)
    )

    if args.output:
        Path(args.output).write_text(content + "\n", encoding="utf-8")
        return
    print(content)


if __name__ == "__main__":
    main()
