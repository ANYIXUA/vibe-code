from __future__ import annotations

import asyncio

import pytest

import app.core.runtime as runtime_module
from app.core.config import Settings
from app.core.runtime import (
    RuntimeContextNotBound,
    RuntimeResources,
    bind_runtime,
    create_database_engine,
    get_runtime,
)
from app.db.session import get_db


def test_runtime_is_available_only_inside_its_bound_context(make_test_runtime) -> None:
    resources = make_test_runtime()

    with pytest.raises(RuntimeContextNotBound):
        get_runtime()

    with bind_runtime(resources):
        assert get_runtime() is resources

    with pytest.raises(RuntimeContextNotBound):
        get_runtime()


def test_nested_runtime_bindings_restore_the_outer_runtime(make_test_runtime) -> None:
    outer_resources = make_test_runtime()
    inner_resources = make_test_runtime()

    with bind_runtime(outer_resources):
        with bind_runtime(inner_resources):
            assert get_runtime() is inner_resources
        assert get_runtime() is outer_resources


async def _read_runtime(resources: RuntimeResources) -> bool:
    return get_runtime() is resources


async def _child_reads_bound_runtime(resources: RuntimeResources) -> bool:
    with bind_runtime(resources):
        return await asyncio.create_task(_read_runtime(resources))


def test_async_child_inherits_parent_runtime_binding(make_test_runtime) -> None:
    assert asyncio.run(_child_reads_bound_runtime(make_test_runtime())) is True


def test_postgres_engine_receives_explicit_queue_pool_settings(monkeypatch) -> None:
    calls: dict[str, object] = {}
    monkeypatch.setattr(
        runtime_module,
        "create_engine",
        lambda url, **kwargs: calls.update(kwargs) or object(),
    )

    create_database_engine(
        Settings(
            database_url_override="postgresql+psycopg://u:p@db/app",
            db_pool_size=7,
            db_max_overflow=3,
            db_pool_timeout_seconds=11,
            db_pool_recycle_seconds=600,
        )
    )

    assert calls["pool_size"] == 7
    assert calls["max_overflow"] == 3
    assert calls["pool_timeout"] == 11
    assert calls["pool_recycle"] == 600
    assert calls["pool_pre_ping"] is True


def test_sqlite_engine_does_not_receive_queue_pool_arguments(monkeypatch) -> None:
    calls: dict[str, object] = {}
    monkeypatch.setattr(
        runtime_module,
        "create_engine",
        lambda url, **kwargs: calls.update(kwargs) or object(),
    )

    create_database_engine(Settings(database_url_override="sqlite:///:memory:"))

    assert "max_overflow" not in calls
    assert "pool_timeout" not in calls


def test_session_dependency_uses_the_bound_runtime_factory(make_test_runtime) -> None:
    with bind_runtime(make_test_runtime()) as runtime:
        session_iterator = get_db()
        session = next(session_iterator)
        try:
            assert session.bind is runtime.engine
        finally:
            session_iterator.close()


def test_runtime_close_closes_redis_and_disposes_both_engines() -> None:
    class TrackableResource:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class TrackableEngine:
        def __init__(self) -> None:
            self.disposed = False

        def dispose(self) -> None:
            self.disposed = True

    redis_client = TrackableResource()
    engine = TrackableEngine()
    readonly_engine = TrackableEngine()
    runtime = RuntimeResources(
        settings=Settings(),
        engine=engine,  # type: ignore[arg-type]
        session_factory=None,  # type: ignore[arg-type]
        redis_client=redis_client,  # type: ignore[arg-type]
        model_gateway=None,  # type: ignore[arg-type]
        readonly_engine=readonly_engine,  # type: ignore[arg-type]
    )

    runtime.close()

    assert redis_client.closed is True
    assert engine.disposed is True
    assert readonly_engine.disposed is True
