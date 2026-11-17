from collections.abc import Generator

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.core.runtime import get_runtime


# 初始化表结构，并在本地 SQLite 上补齐兼容字段；生产入口通过 Alembic 管理结构。
def init_db() -> None:
    from app.db import models  # noqa: F401
    from app.db.base import Base

    engine = get_runtime().engine
    if engine.dialect.name != "sqlite":
        Base.metadata.create_all(bind=engine)
        return

    with engine.connect() as connection:
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            Base.metadata.create_all(bind=connection)
            _ensure_local_sqlite_schema(connection)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise


# 在初始化写事务内检查历史 SQLite 表，补齐缺失字段和索引。
def _ensure_local_sqlite_schema(connection: Connection) -> None:
    inspector = inspect(connection)
    table_names = set(inspector.get_table_names())
    if "codeagent_model_calls" in table_names and "attachment_request" not in {
        column["name"] for column in inspector.get_columns("codeagent_model_calls")
    }:
        connection.execute(text("ALTER TABLE codeagent_model_calls ADD COLUMN attachment_request JSON NULL"))
    if "codeagent_tasks" not in table_names:
        return
    column_names = {column["name"] for column in inspector.get_columns("codeagent_tasks")}
    tool_call_columns = (
        {column["name"] for column in inspector.get_columns("codeagent_tool_calls")}
        if "codeagent_tool_calls" in table_names
        else set()
    )
    if "agent_name" not in column_names:
        connection.execute(
            text("ALTER TABLE codeagent_tasks ADD COLUMN agent_name VARCHAR(80) DEFAULT 'general'")
        )
    if "state_version" not in column_names:
        connection.execute(
            text(
                "ALTER TABLE codeagent_tasks "
                "ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0"
            )
        )
    connection.execute(
        text("UPDATE codeagent_tasks SET state_version = 0 WHERE state_version IS NULL")
    )
    if "execution_claim_id" not in column_names:
        connection.execute(
            text("ALTER TABLE codeagent_tasks ADD COLUMN execution_claim_id VARCHAR(64) NULL")
        )
    for column in ("cancel_requested_at", "heartbeat_at", "lease_expires_at"):
        if column not in column_names:
            connection.execute(text(f"ALTER TABLE codeagent_tasks ADD COLUMN {column} DATETIME NULL"))
    if (
        "codeagent_tool_calls" in table_names
        and "execution_claim_id" not in tool_call_columns
    ):
        connection.execute(
            text(
                "ALTER TABLE codeagent_tool_calls "
                "ADD COLUMN execution_claim_id VARCHAR(64) NULL"
            )
        )
    if (
        "codeagent_tool_calls" in table_names
        and "result_trust" not in tool_call_columns
    ):
        connection.execute(
            text(
                "ALTER TABLE codeagent_tool_calls "
                "ADD COLUMN result_trust VARCHAR(16) NULL"
            )
        )
    if "codeagent_tool_calls" in table_names:
        if "observation_status" not in tool_call_columns:
            connection.execute(text("ALTER TABLE codeagent_tool_calls ADD COLUMN observation_status VARCHAR(32) NULL"))
        if "observation_error_code" not in tool_call_columns:
            connection.execute(text("ALTER TABLE codeagent_tool_calls ADD COLUMN observation_error_code TEXT NULL"))
        if "side_effect_key" not in tool_call_columns:
            connection.execute(text("ALTER TABLE codeagent_tool_calls ADD COLUMN side_effect_key VARCHAR(255) NULL"))
        if "task_execution_claim_id" not in tool_call_columns:
            connection.execute(text("ALTER TABLE codeagent_tool_calls ADD COLUMN task_execution_claim_id VARCHAR(64) NULL"))
        connection.execute(text("CREATE INDEX IF NOT EXISTS ix_codeagent_tool_calls_side_effect_key ON codeagent_tool_calls (side_effect_key)"))
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_codeagent_tool_calls_task_status_result_trust "
                "ON codeagent_tool_calls (task_id, status, result_trust)"
            )
        )


# 为一次请求提供独立数据库会话，并在依赖退出时关闭。
def get_db() -> Generator[Session, None, None]:
    db = get_runtime().session_factory()
    try:
        yield db
    finally:
        db.close()
