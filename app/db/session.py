from collections.abc import Generator

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.core.runtime import get_runtime


def SessionLocal() -> Session:
    """Compatibility session accessor while entrypoints migrate to RuntimeResources."""
    return get_runtime().session_factory()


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
    if "codeagent_tasks" not in inspector.get_table_names():
        return
    column_names = {column["name"] for column in inspector.get_columns("codeagent_tasks")}
    if "agent_name" not in column_names:
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE codeagent_tasks ADD COLUMN agent_name VARCHAR(80) DEFAULT 'general'")
            )


def get_db() -> Generator[Session, None, None]:
    db = get_runtime().session_factory()
    try:
        yield db
    finally:
        db.close()
