from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from app.api.router import api_router
from app.core.config import Settings, load_settings
from app.core.errors import register_exception_handlers
from app.core.logging import setup_logging
from app.core.observability import metrics_response, observability_middleware
from app.core.runtime import (
    RuntimeResources,
    bind_runtime,
    create_runtime_resources,
    get_runtime,
)
from app.db.session import init_db
from app.services.users import ensure_development_demo_user


logger = logging.getLogger(__name__)
STATIC_CONSOLE_DIR = Path(__file__).resolve().parent / "static" / "console"


def create_app(
    settings: Settings | None = None,
    resources: RuntimeResources | None = None,
) -> FastAPI:
    """Build an API whose process resources are created and bound only at startup."""

    @asynccontextmanager
    async def lifespan(active_app: FastAPI):
        active_settings = resources.settings if resources is not None else settings or load_settings()
        setup_logging(active_settings.log_level)
        active_settings.validate_runtime_security()
        runtime = resources or create_runtime_resources(active_settings)
        try:
            active_app.title = runtime.settings.app_name
            if not getattr(active_app.state, "runtime_routes_configured", False):
                active_app.include_router(api_router, prefix=runtime.settings.api_v1_prefix)
                if STATIC_CONSOLE_DIR.exists():
                    active_app.mount(
                        "/console",
                        StaticFiles(directory=str(STATIC_CONSOLE_DIR), html=True),
                        name="codeagent-console",
                    )
                active_app.state.runtime_routes_configured = True
            with bind_runtime(runtime):
                active_app.state.runtime = runtime
                if runtime.settings.should_auto_init_db:
                    init_db()
                if runtime.settings.auth_bootstrap_enabled:
                    db = runtime.session_factory()
                    try:
                        ensure_development_demo_user(db, runtime.settings)
                    finally:
                        db.close()
                yield
        finally:
            active_app.state.runtime = None
            runtime.close()

    active_app = FastAPI(
        title="CodeAgent enterprise engineering assistant",
        version="0.1.0",
        description="CodeAgent enterprise engineering assistant",
        lifespan=lifespan,
    )
    register_exception_handlers(active_app)

    async def bind_request_runtime(
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        with bind_runtime(request.app.state.runtime):
            return await call_next(request)

    active_app.middleware("http")(observability_middleware)
    active_app.middleware("http")(bind_request_runtime)

    @active_app.get("/metrics")
    def metrics() -> object:
        return metrics_response()

    @active_app.get("/")
    def root() -> dict[str, str]:
        active_settings = get_runtime().settings
        logger.info("Root endpoint accessed", extra={"path": "/"})
        return {"status": "ok", "message": f"{active_settings.app_name} is running"}

    return active_app


# ASGI servers may continue to import app.main:app; construction is intentionally
# resource-free and all settings/resource work is deferred to the lifespan.
app = create_app()
