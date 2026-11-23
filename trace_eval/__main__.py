import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from .report import build_report, markdown
from .traces import CONFIG_KEYS, api_reader, collect


def read_rows(files):
    for path in files:
        with path.open(encoding="utf-8-sig") as stream:
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    raise ValueError(f"{path.name} 第 {number} 行 JSON 无效") from None
                if not isinstance(row, dict):
                    raise ValueError(f"{path.name} 第 {number} 行应为 JSON 对象")
                yield row


def write_text(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        temporary.write_text(content, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m trace_eval", description="CodeAgent 任务轨迹采集与评测")
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("collect", help="采集当前账号可读取的任务")
    fetch.add_argument("task_id")
    fetch.add_argument("--api-base", default="http://127.0.0.1:8000/api/v1")
    fetch.add_argument("--case-id", help="同一案例跨版本使用相同标识，默认使用任务 ID")
    fetch.add_argument("--variant", default="current")
    fetch.add_argument("--repeat", type=int, default=1)
    for field in CONFIG_KEYS:
        fetch.add_argument("--" + field, help=f"本次实验的 {field} 标签")
    fetch.add_argument("--page-size", type=int, default=50)
    fetch.add_argument("--max-events", type=int, default=10000)
    fetch.add_argument("--out", type=Path, required=True, help="单次运行的 JSONL 文件")
    score = commands.add_parser("report", help="生成单次诊断、批量统计和配对实验报告")
    score.add_argument("files", type=Path, nargs="+", help="一个或多个轨迹 JSONL 文件")
    score.add_argument("--cases", type=Path, help="案例约束 JSONL")
    score.add_argument("--reviews", type=Path, help="独立复核 JSONL")
    score.add_argument("--compare", nargs=2, metavar=("BASELINE", "CANDIDATE"))
    score.add_argument("--out-dir", type=Path, help="输出 report.json 和 report.md，省略时在终端展示报告")
    args = parser.parse_args(argv)
    try:
        if args.command == "collect":
            reader = api_reader(args.api_base, os.environ.get("CODEAGENT_EVAL_TOKEN"))
            config = {key: getattr(args, key) for key in CONFIG_KEYS if getattr(args, key)}
            trace = collect(args.task_id, reader, page_size=args.page_size, max_events=args.max_events,
                            case_id=args.case_id or args.task_id, variant=args.variant, repeat=args.repeat, config=config)
            write_text(args.out, json.dumps(trace, ensure_ascii=False) + "\n")
        else:
            report = build_report(read_rows(args.files), read_rows([args.cases]) if args.cases else (),
                                  read_rows([args.reviews]) if args.reviews else (), args.compare)
            rendered = markdown(report)
            if args.out_dir:
                write_text(args.out_dir / "report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
                write_text(args.out_dir / "report.md", rendered)
            else:
                print(rendered, end="")
    except (ValueError, OSError) as exc:
        parser.exit(2, f"评测失败：{exc}\n")
    return 0


if __name__ == "__main__":
    if os.name == "nt" and not os.environ.get("PYTHONIOENCODING"):
        for stream in (sys.stdout, sys.stderr):
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8")
    sys.exit(main())
