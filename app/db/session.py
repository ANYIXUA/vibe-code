from collections.abc import Generator

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.core.runtime import get_runtime


def init_db() -> None:
    from app.db import models  # noqa: F401
    from app.db.base import Base

    Base.metadata.create_all(bind=get_runtime().engine)
    _ensure_local_sqlite_schema()


def _ensure_local_sqlite_schema() -> None:
    engine = get_runtime().engine
    if engine.dialect.name != "sqlite":
        return
    inspector = inspect(engine)
    table_names = set(inspector.get_table_names())
    if "codeagent_tasks" not in table_names:
        return
    column_names = {column["name"] for column in inspector.get_columns("codeagent_tasks")}
    tool_call_columns = (
        {column["name"] for column in inspector.get_columns("codeagent_tool_calls")}
        if "codeagent_tool_calls" in table_names
        else set()
    )
    with engine.begin() as connection:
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


def get_db() -> Generator[Session, None, None]:
    db = get_runtime().session_factory()
    try:
        yield db
    finally:
        db.close()
