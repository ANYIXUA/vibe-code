from __future__ import annotations

import pytest
import pytest_socket
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.network_policy import golden_offline_enabled


class _FakeRedis:
    def close(self) -> None:
        pass


class _FakeModelGateway:
    pass


@pytest.fixture
def make_test_runtime():
    """Create isolated RuntimeResources and dispose their in-memory engines after a test."""
    from app.core.config import Settings
    from app.core.runtime import RuntimeResources

    runtimes: list[RuntimeResources] = []

    def _make(settings: Settings | None = None) -> RuntimeResources:
        engine = create_engine("sqlite:///:memory:")
        active_settings = settings or Settings(
            database_url_override="sqlite:///:memory:",
            jwt_secret_key="test-runtime-jwt-secret-" + "j" * 32,
            alert_webhook_token="test-runtime-alert-token-" + "a" * 32,
            codeagent_confirmation_secret="test-runtime-confirmation-secret-" + "c" * 32,
        )
        runtime = RuntimeResources(
            settings=active_settings,
            engine=engine,
            session_factory=sessionmaker(bind=engine, autoflush=False, autocommit=False),
            redis_client=_FakeRedis(),
            model_gateway=_FakeModelGateway(),
            readonly_engine=None,
        )
        runtimes.append(runtime)
        return runtime

    yield _make

    for runtime in runtimes:
        runtime.engine.dispose()


@pytest.fixture
def bound_test_runtime(make_test_runtime):
    """Bind explicit process resources for direct service-function tests."""
    from app.core.runtime import bind_runtime
    from app.services.codeagent_mcp_client import close_codeagent_mcp_client
    from app.services.codeagent_sandbox_tools import close_sandbox_tool_executor

    with bind_runtime(make_test_runtime()) as runtime:
        try:
            yield runtime
        finally:
            close_codeagent_mcp_client()
            close_sandbox_tool_executor()


@pytest.fixture(autouse=True)
def _disable_real_network_for_offline_golden_tests():
    """Make a pytest process fail immediately if an offline Golden run opens a socket."""
    if not golden_offline_enabled():
        yield
        return

    pytest_socket.disable_socket(allow_unix_socket=True)
    try:
        yield
    finally:
        pytest_socket.enable_socket()
