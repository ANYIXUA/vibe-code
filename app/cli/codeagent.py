"""Foreground CodeAgent for a user-selected local Git working tree."""
from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Sequence


def resolve_workspace(start: Path) -> Path:
    """Ask Git for the selected worktree, without inherited repository overrides."""
    start = start.expanduser().resolve()
    if not start.is_dir():
        raise ValueError("Git 工作目录不存在或不是目录。")
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    environment["GIT_OPTIONAL_LOCKS"] = "0"

    def query(flag: str) -> str:
        try:
            result = subprocess.run(
                ["git", "-C", str(start), "rev-parse", flag],
                env=environment, capture_output=True, timeout=10, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("无法运行 Git 工作树预检，请检查 Git 安装及目录权限。") from exc
        if result.returncode:
            raise ValueError("所选目录不是可访问的 Git 工作树（不支持 bare 仓库）。")
        return result.stdout.decode("utf-8", errors="strict").rstrip("\r\n")

    if query("--is-inside-work-tree") != "true":
        raise ValueError("所选目录不是 Git 工作树（不支持 bare 仓库或 .git 目录）。")
    return Path(query("--show-toplevel")).resolve(strict=True)


def load_allowed_commands(path: Path | None) -> list[list[str]]:
    if path is None:
        return []
    try:
        with path.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError("授权文件超过 64 KiB。")
        value = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("无法读取 --allow-tests 指定的 UTF-8 JSON 文件。") from exc
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("授权文件必须是至多 100 个 argv 数组的列表。")
    for argv in value:
        if not isinstance(argv, list) or not argv or not all(
            isinstance(arg, str) and "\x00" not in arg for arg in argv
        ) or not argv[0].strip():
            raise ValueError("每条授权命令必须是非空字符串 argv 数组，且不能含 NUL。")
    return value


def _approve_command(argv: list[str]) -> bool:
    # stdout belongs to the final report, including during interactive approval.
    print("允许在仓库中执行以下命令？", file=sys.stderr)
    print(json.dumps(argv, ensure_ascii=False), file=sys.stderr)
    print("命令具有当前用户的系统权限。输入 yes 执行，其他输入拒绝：", end=" ", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().casefold() == "yes"


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="codeagent", description="本地代码编辑和批量解压，无需启动服务。")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="在前台执行一次本地仓库任务")
    run.add_argument("query", help="任务描述")
    run.add_argument("--workspace", type=Path, help="Git 工作树或其子目录，默认当前目录")
    run.add_argument("--read-only", action="store_true", help="只允许读取与查看差异，禁止写入及运行项目命令")
    run.add_argument("--allow-tests", type=Path, help="本次运行允许的完整 argv 列表（UTF-8 JSON）")
    extract = commands.add_parser("extract", help="批量解压指定文件夹中的 ZIP，无需 Git 或模型配置")
    extract.add_argument("directory", type=Path, help="压缩包所在文件夹；每个 ZIP 解压到同目录下的同名子目录")
    try:
        args = parser.parse_args(argv)
        if args.command == "run" and not args.query.strip():
            parser.error("任务描述不能为空。")
    except SystemExit as exc:
        return int(exc.code)

    if args.command == "extract":
        from app.services.codeagent_local_archives import extract_archives

        try:
            result = extract_archives(args.directory, progress=lambda message: print(message, file=sys.stderr, flush=True))
        except (ValueError, OSError) as exc:
            print(f"目录预检失败：{exc}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            print("解压已中断。", file=sys.stderr)
            return 130
        print(result.report)
        return result.exit_code

    try:
        root = resolve_workspace(args.workspace or Path.cwd())
        allowed_commands = load_allowed_commands(args.allow_tests)
        from app.core.config import Settings
        from app.services.codeagent_local_model import build_local_model

        # A repository cannot silently choose the endpoint receiving its code.
        settings = Settings(_env_file=None)
        deadline = time.monotonic() + settings.codeagent_agent_deadline_seconds
        model = build_local_model(settings, deadline=deadline)
    except (ValueError, OSError) as exc:
        print(f"预检失败：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("预检已中断，未执行任务。", file=sys.stderr)
        return 130

    from app.services.codeagent_local_runtime import run_local

    print(f"工作树：{root}；模式：{'只读' if args.read_only else '允许编辑'}", file=sys.stderr, flush=True)
    try:
        result = run_local(
            args.query, root, settings, model,
            read_only=args.read_only, allowed_commands=allowed_commands,
            approve=_approve_command if sys.stdin.isatty() and not args.read_only else None,
            progress=lambda message: print(message, file=sys.stderr, flush=True),
            deadline=deadline,
        )
    except KeyboardInterrupt:
        print("运行已中断。已写入的文件保留在工作树，请查看差异。")
        return 130
    if result.diagnostics:
        print(result.diagnostics, file=sys.stderr)
    print(result.report)
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
