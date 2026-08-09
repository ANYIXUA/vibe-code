from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from redis import Redis
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.services.model_gateway import ModelGateway


@dataclass(frozen=True)
class RuntimeResources:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Any]
    redis_client: Redis
    model_gateway: ModelGateway
    readonly_engine: Engine | None

    def close(self) -> None:
        errors = _cleanup_runtime_resources(
            redis_client=self.redis_client,
            engine=self.engine,
            readonly_engine=self.readonly_engine,
        )
        if errors:
            raise errors[0]


class RuntimeContextNotBound(RuntimeError):
    pass


def _cleanup_runtime_resources(
    *,
    redis_client: Redis | None,
    engine: Engine | None,
    readonly_engine: Engine | None,
) -> list[Exception]:
    errors: list[Exception] = []
    cleanup_steps = []
    if redis_client is not None:
        cleanup_steps.append(redis_client.close)
    if engine is not None:
        cleanup_steps.append(engine.dispose)
    if readonly_engine is not None and readonly_engine is not engine:
        cleanup_steps.append(readonly_engine.dispose)
    for cleanup in cleanup_steps:
        try:
            cleanup()
        except Exception as exc:
            errors.append(exc)
    return errors


def create_database_engine(settings: Settings, *, readonly: bool = False) -> Engine:
    url = settings.readonly_database_url if readonly else settings.database_url
    if make_url(url).get_backend_name() == "sqlite":
        return create_engine(url, pool_pre_ping=settings.db_pool_pre_ping)
    return create_engine(
        url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_seconds,
        pool_recycle=settings.db_pool_recycle_seconds,
        pool_pre_ping=settings.db_pool_pre_ping,
    )


def create_runtime_resources(settings: Settings) -> RuntimeResources:
    engine: Engine | None = None
    readonly_engine: Engine | None = None
    redis_client: Redis | None = None
    try:
        engine = create_database_engine(settings)
        readonly_database_url = settings.readonly_database_url.strip()
        readonly_engine = (
            create_database_engine(settings, readonly=True) if readonly_database_url else None
        )
        redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
        model_gateway = ModelGateway(settings)
    except Exception:
        _cleanup_runtime_resources(
            redis_client=redis_client,
            engine=engine,
            readonly_engine=readonly_engine,
        )
        raise
    return RuntimeResources(
        settings=settings,
        engine=engine,
        session_factory=sessionmaker(bind=engine, autoflush=False, autocommit=False),
        redis_client=redis_client,
        model_gateway=model_gateway,
        readonly_engine=readonly_engine,
    )


_runtime_var: ContextVar[RuntimeResources | None] = ContextVar("runtime_resources", default=None)


@contextmanager
def bind_runtime(resources: RuntimeResources) -> Iterator[RuntimeResources]:
    token = _runtime_var.set(resources)
    try:
        yield resources
    finally:
        _runtime_var.reset(token)


def get_runtime() -> RuntimeResources:
    resources = _runtime_var.get()
    if resources is None:
        raise RuntimeContextNotBound("RuntimeResources must be bound by an entrypoint.")
    return resources
