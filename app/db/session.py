from collections.abc import Generator

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings


settings = get_settings()
engine = create_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def init_db() -> None:
    from app.db import models  # noqa: F401
    from app.db.base import Base

    Base.metadata.create_all(bind=engine)
    _ensure_local_sqlite_schema()


def _ensure_local_sqlite_schema() -> None:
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
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
