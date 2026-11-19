from collections.abc import Generator

from sqlalchemy.orm import Session

from app.core.runtime import get_runtime


# 为一次请求提供独立数据库会话，并在依赖退出时关闭。
def get_db() -> Generator[Session, None, None]:
    db = get_runtime().session_factory()
    try:
        yield db
    finally:
        db.close()
