from __future__ import annotations

import argparse

from app.core.config import load_settings
from app.core.logging import setup_logging
from app.core.runtime import bind_runtime, create_runtime_resources
from app.services.task_queue import list_codeagent_dlq_entries, replay_codeagent_dlq_entry


# 解析命令行参数，用于将指定死信消息重新投递到任务流。
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Inspect or redeliver DLQ transport messages. Terminal tasks stay terminal; use the task fork API for a new execution.")
    parser.add_argument("--entry-id", help="Redis Stream entry id to replay.")
    parser.add_argument("--delete-after-replay", action="store_true", help="Delete the DLQ entry after replay.")
    parser.add_argument("--limit", type=int, default=20, help="Number of latest DLQ entries to list.")
    return parser.parse_args()


# 命令行入口：将指定死信消息重新投递到任务流，并管理所需运行资源。
def main() -> None:
    args = parse_args()
    settings = load_settings()
    setup_logging(settings.log_level)
    settings.validate_runtime_security()
    runtime = create_runtime_resources(settings)
    try:
        with bind_runtime(runtime):
            if args.entry_id:
                task_id = replay_codeagent_dlq_entry(
                    args.entry_id,
                    settings=settings,
                    delete_after_replay=args.delete_after_replay,
                )
                print(f"Redelivered DLQ entry {args.entry_id} for task {task_id}; terminal tasks are skipped. Use POST /api/v1/code-agent/tasks/<task_id>/fork for a new execution.")
                return
            for entry in list_codeagent_dlq_entries(limit=args.limit, settings=settings):
                print(
                    f"{entry.entry_id} task={entry.task_id} retries={entry.retry_count} "
                    f"failed_at={entry.failed_at} error={entry.error_message}"
                )
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
