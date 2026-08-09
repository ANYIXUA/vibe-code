from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from redis import Redis
from sqlalchemy import Engine, create_engine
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


class RuntimeContextNotBound(RuntimeError):
    pass


def create_runtime_resources(settings: Settings) -> RuntimeResources:
    engine = create_engine(settings.database_url, pool_pre_ping=True)
    readonly_database_url = settings.readonly_database_url.strip()
    readonly_engine = (
        create_engine(readonly_database_url, pool_pre_ping=True) if readonly_database_url else None
    )
    return RuntimeResources(
        settings=settings,
        engine=engine,
        session_factory=sessionmaker(bind=engine, autoflush=False, autocommit=False),
        redis_client=Redis.from_url(settings.redis_url, decode_responses=True),
        model_gateway=ModelGateway(settings),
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
