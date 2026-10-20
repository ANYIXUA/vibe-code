from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from redis.exceptions import ResponseError

from app.core.config import Settings
from app.core.runtime import get_runtime


@dataclass(frozen=True)
class CodeAgentQueueMessage:
    # Redis Stream 消息只保存 task_id，完整上下文从数据库任务表读取。
    message_id: str
    task_id: str
    source: str


@dataclass(frozen=True)
class CodeAgentDlqEntry:
    entry_id: str
    task_id: str
    error_message: str
    retry_count: int
    source_message_id: str | None
    failed_at: str | None


# 为尚未迁移到运行时入口的调用方提供兼容 Redis 客户端访问。
def get_redis_client():
    """为尚未迁移到统一入口的调用方提供兼容访问器。"""
    return get_runtime().redis_client


# 优先使用显式设置，否则读取当前运行时绑定的队列配置。
def _active_settings(settings: Settings | None) -> Settings:
    return settings or get_runtime().settings


# 生成带 UTC 时区的 ISO 时间戳，供队列载荷记录投递时间。
def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# 从流起点创建消费者组，并仅忽略组已存在的 BUSYGROUP 错误。
def ensure_codeagent_consumer_group(settings: Settings | None = None) -> None:
    # 消费者组不存在时创建；已存在的 BUSYGROUP 异常可以忽略。
    active_settings = _active_settings(settings)
    try:
        get_runtime().redis_client.xgroup_create(
            name=active_settings.redis_codeagent_stream,
            groupname=active_settings.redis_codeagent_group,
            id="0",
            mkstream=True,
        )
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


# 将任务标识和来源写入 Redis Stream，完整执行上下文由数据库保存。
def enqueue_codeagent_task(
    task_id: str,
    settings: Settings | None = None,
    reason: str = "new_request",
) -> str:
    # API 入队只写轻量消息，避免 Redis 中保存大段 prompt 或敏感上下文。
    active_settings = _active_settings(settings)
    payload = {"task_id": task_id, "source": reason, "queued_at": _utc_now_iso()}
    return str(get_runtime().redis_client.xadd(active_settings.redis_codeagent_stream, payload))


# 过滤缺少任务标识的流记录，并规范化为队列消息对象。
def _parse_stream_entries(
    entries: list[tuple[str, dict[str, str]]],
    source: str,
) -> list[CodeAgentQueueMessage]:
    messages = []
    for message_id, fields in entries:
        task_id = fields.get("task_id")
        if task_id:
            messages.append(
                CodeAgentQueueMessage(
                    message_id=str(message_id),
                    task_id=str(task_id),
                    source=fields.get("source", source),
                )
            )
    return messages


# 通过消费者组阻塞读取一条新消息，尚未确认前由 Redis 保留待处理记录。
def read_codeagent_task_message(
    consumer_name: str,
    settings: Settings | None = None,
) -> CodeAgentQueueMessage | None:
    # 读取 “>” 表示只取消费者组里的新消息。
    active_settings = _active_settings(settings)
    ensure_codeagent_consumer_group(active_settings)
    response = get_runtime().redis_client.xreadgroup(
        groupname=active_settings.redis_codeagent_group,
        consumername=consumer_name,
        streams={active_settings.redis_codeagent_stream: ">"},
        count=1,
        block=active_settings.redis_stream_block_milliseconds,
    )
    if not response:
        return None
    _, entries = response[0]
    parsed = _parse_stream_entries(entries, source="stream_new")
    return parsed[0] if parsed else None


# 认领超过空闲阈值的待确认消息，支持 Worker 崩溃后的消费恢复。
def claim_stale_codeagent_task_messages(
    consumer_name: str,
    settings: Settings | None = None,
    count: int = 10,
) -> list[CodeAgentQueueMessage]:
    # xautoclaim 用来认领长时间 pending 的消息，处理 Worker 崩溃后的恢复。
    active_settings = _active_settings(settings)
    ensure_codeagent_consumer_group(active_settings)
    _, entries, _ = get_runtime().redis_client.xautoclaim(
        name=active_settings.redis_codeagent_stream,
        groupname=active_settings.redis_codeagent_group,
        consumername=consumer_name,
        min_idle_time=max(1000, active_settings.redis_claim_idle_seconds * 1000),
        start_id="0-0",
        count=max(1, count),
    )
    return _parse_stream_entries(entries, source="stream_reclaimed")


# 在消费者组中确认已处理消息，解除其待确认状态。
def acknowledge_codeagent_task_message(
    message_id: str,
    settings: Settings | None = None,
) -> int:
    active_settings = _active_settings(settings)
    return int(
        get_runtime().redis_client.xack(
            active_settings.redis_codeagent_stream,
            active_settings.redis_codeagent_group,
            message_id,
        )
    )


# 将任务放入按下次执行时间排序的重试集合，支持指定绝对时间。
def schedule_codeagent_task_retry(
    task_id: str,
    settings: Settings | None = None,
    delay_seconds: int | float = 0,
    run_at_timestamp: float | None = None,
) -> float:
    # 延迟重试放到 ZSET，score 是下次允许重新入队的时间戳。
    active_settings = _active_settings(settings)
    score = run_at_timestamp if run_at_timestamp is not None else time.time() + max(delay_seconds, 0)
    get_runtime().redis_client.zadd(active_settings.redis_codeagent_retry_schedule, {task_id: score})
    return float(score)


# 批量选择到期任务，并用 Redis 事务将重新入流和移除调度记录一起执行。
def flush_due_codeagent_retries(
    settings: Settings | None = None,
    limit: int = 100,
) -> list[str]:
    # 把到期的重试任务从 ZSET 刷回 Redis Stream，重新进入消费者组处理。
    active_settings = _active_settings(settings)
    client = get_runtime().redis_client
    task_ids = client.zrangebyscore(
        active_settings.redis_codeagent_retry_schedule,
        "-inf",
        time.time(),
        start=0,
        num=max(1, limit),
    )
    if not task_ids:
        return []
    # 本批重新入流与移除调度项一并提交；候选选择发生在事务之前。
    pipe = client.pipeline(transaction=True)
    for task_id in task_ids:
        pipe.xadd(
            active_settings.redis_codeagent_stream,
            {"task_id": str(task_id), "source": "retry_schedule", "queued_at": _utc_now_iso()},
        )
        pipe.zrem(active_settings.redis_codeagent_retry_schedule, str(task_id))
    pipe.execute()
    return [str(task_id) for task_id in task_ids]


# 将失败上下文写入死信流，保留错误、重试次数与源消息用于排障。
def push_codeagent_task_to_dlq(
    task_id: str,
    error_message: str,
    retry_count: int,
    source_message_id: str | None,
    settings: Settings | None = None,
) -> str:
    # 超过最大重试次数后写入 DLQ，保留错误和原始消息 id 方便运维重放。
    active_settings = _active_settings(settings)
    payload = {
        "task_id": task_id,
        "error_message": error_message,
        "retry_count": str(retry_count),
        "source_message_id": source_message_id or "",
        "failed_at": _utc_now_iso(),
    }
    return str(get_runtime().redis_client.xadd(active_settings.redis_codeagent_dlq_stream, payload))


# 从最新到最旧读取死信记录，并恢复重试次数及可选来源字段。
def list_codeagent_dlq_entries(
    limit: int = 20,
    settings: Settings | None = None,
) -> list[CodeAgentDlqEntry]:
    active_settings = _active_settings(settings)
    raw_entries = get_runtime().redis_client.xrevrange(active_settings.redis_codeagent_dlq_stream, count=limit)
    return [
        CodeAgentDlqEntry(
            entry_id=str(entry_id),
            task_id=str(fields.get("task_id", "")),
            error_message=str(fields.get("error_message", "")),
            retry_count=int(fields.get("retry_count", "0") or 0),
            source_message_id=fields.get("source_message_id") or None,
            failed_at=fields.get("failed_at") or None,
        )
        for entry_id, fields in raw_entries
    ]


# 读取死信中的任务标识重新投递，可按要求在成功投递后删除原死信。
def replay_codeagent_dlq_entry(
    entry_id: str,
    settings: Settings | None = None,
    delete_after_replay: bool = False,
) -> str:
    active_settings = _active_settings(settings)
    client = get_runtime().redis_client
    raw = client.xrange(active_settings.redis_codeagent_dlq_stream, min=entry_id, max=entry_id, count=1)
    if not raw:
        raise ValueError(f"DLQ entry not found: {entry_id}")
    _, fields = raw[0]
    task_id = str(fields.get("task_id", "")).strip()
    if not task_id:
        raise ValueError(f"DLQ entry {entry_id} does not contain task_id")
    enqueue_codeagent_task(task_id=task_id, settings=active_settings, reason="dlq_replay")
    if delete_after_replay:
        client.xdel(active_settings.redis_codeagent_dlq_stream, entry_id)
    return task_id


# 兼容旧列表队列入口，阻塞弹出载荷并提取任务标识。
def dequeue_codeagent_task(settings: Settings | None = None) -> str | None:
    active_settings = _active_settings(settings)
    item = get_runtime().redis_client.brpop(
        active_settings.redis_codeagent_queue,
        timeout=active_settings.redis_block_timeout_seconds,
    )
    if not item:
        return None
    _, payload = item
    return json.loads(payload).get("task_id")
