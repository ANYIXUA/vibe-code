from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import RLock
from typing import Any

from redis import Redis
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.services.model_gateway import ModelGateway


class RuntimeManagedResources:
    """以线程安全的方式，由每个运行实例持有其惰性创建的进程资源。"""

    # 初始化受锁保护的惰性资源登记表与关闭状态。
    def __init__(self) -> None:
        self._lock = RLock()
        self._resources: dict[str, Any] = {}
        self._closed = False

    # 在资源锁内复用或首次创建指定资源，关闭后拒绝继续创建。
    def get_or_create(self, name: str, factory: Callable[[], Any]) -> Any:
        with self._lock:
            if self._closed:
                raise RuntimeError("RuntimeResources is already closed.")
            if name not in self._resources:
                self._resources[name] = factory()
            return self._resources[name]

    # 先从登记表移除单个资源，再调用其关闭方法并收集异常。
    def close_resource(self, name: str) -> list[Exception]:
        with self._lock:
            resource = self._resources.pop(name, None)
        return _close_managed_resources((resource,))

    # 将登记表标记为关闭，并按创建顺序的逆序释放资源。
    def close_all(self) -> list[Exception]:
        with self._lock:
            if self._closed:
                return []
            self._closed = True
            resources = tuple(reversed(tuple(self._resources.values())))
            self._resources.clear()
        return _close_managed_resources(resources)


class _RuntimeCloseState:
    # 初始化用于防止重复关闭的状态锁和标记。
    def __init__(self) -> None:
        self._lock = RLock()
        self._closed = False

    # 原子声明首次关闭权，使后续重复关闭操作直接跳过。
    def begin_close(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._closed = True
            return True


@dataclass(frozen=True)
class RuntimeResources:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Any]
    redis_client: Redis
    model_gateway: ModelGateway
    readonly_engine: Engine | None
    managed_resources: RuntimeManagedResources = field(
        default_factory=RuntimeManagedResources,
        repr=False,
        compare=False,
    )
    _close_state: _RuntimeCloseState = field(
        default_factory=_RuntimeCloseState,
        init=False,
        repr=False,
        compare=False,
    )

    # 通过当前运行实例的资源登记表复用 MCP 等惰性资源。
    def get_or_create_managed_resource(self, name: str, factory: Callable[[], Any]) -> Any:
        return self.managed_resources.get_or_create(name, factory)

    # 关闭一个受管资源，并向调用方报告其释放异常。
    def close_managed_resource(self, name: str) -> None:
        errors = self.managed_resources.close_resource(name)
        if errors:
            raise errors[0]

    # 幂等释放受管资源、Redis 客户端与数据库连接池。
    def close(self) -> None:
        if not self._close_state.begin_close():
            return
        errors = self.managed_resources.close_all()
        errors.extend(
            _cleanup_runtime_resources(
                redis_client=self.redis_client,
                engine=self.engine,
                readonly_engine=self.readonly_engine,
            )
        )
        if errors:
            raise errors[0]


class RuntimeContextNotBound(RuntimeError):
    pass


# 逐项关闭 Redis 与数据库资源，即使某项失败也继续释放其他资源。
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


# 调用资源对象的关闭接口，并收集各项释放异常。
def _close_managed_resources(resources: tuple[Any | None, ...]) -> list[Exception]:
    errors: list[Exception] = []
    for resource in resources:
        if resource is None:
            continue
        close = getattr(resource, "close", None)
        if not callable(close):
            continue
        try:
            close()
        except Exception as exc:
            errors.append(exc)
    return errors


# 根据 SQLite 或服务端数据库的差异配置连接池。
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


# 组装数据库、Redis 与模型网关；初始化中途失败时释放已创建资源。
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


# 临时绑定当前运行资源，并在退出上下文时恢复此前的绑定。
@contextmanager
def bind_runtime(resources: RuntimeResources) -> Iterator[RuntimeResources]:
    token = _runtime_var.set(resources)
    try:
        yield resources
    finally:
        _runtime_var.reset(token)


# 读取入口显式绑定的运行资源，缺少绑定时立即报错。
def get_runtime() -> RuntimeResources:
    resources = _runtime_var.get()
    if resources is None:
        raise RuntimeContextNotBound("RuntimeResources must be bound by an entrypoint.")
    return resources
