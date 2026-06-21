import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.core.config import get_settings
from app.core.logging import setup_logging
from app.core.observability import metrics_response, observability_middleware
from app.db.session import init_db


settings = get_settings()
setup_logging(settings.log_level)
settings.validate_production_safety()
logger = logging.getLogger(__name__)
STATIC_CONSOLE_DIR = Path(__file__).resolve().parent / "static" / "console"

# FastAPI 是后端总入口，业务 API、React 控制台和 Prometheus 指标都从这里挂载。
app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="CodeAgent enterprise engineering assistant",
)
app.include_router(api_router, prefix=settings.api_v1_prefix)

# React/Vite 构建产物输出到 app/static/console，后端继续以 /console/ 统一托管。
if STATIC_CONSOLE_DIR.exists():
    app.mount("/console", StaticFiles(directory=str(STATIC_CONSOLE_DIR), html=True), name="codeagent-console")

# 中间件负责记录 HTTP 请求数量、耗时等 Prometheus 指标。
app.middleware("http")(observability_middleware)


@app.on_event("startup")
def initialize_local_sandbox_database() -> None:
    # 本地 SQLite 沙盒自动建表，生产环境仍然依赖 Alembic 迁移。
    if settings.should_auto_init_db:
        init_db()


@app.get("/metrics")
def metrics() -> object:
    return metrics_response()


@app.get("/")
def root() -> dict[str, str]:
    logger.info("Root endpoint accessed", extra={"path": "/"})
    return {"status": "ok", "message": f"{settings.app_name} is running"}
