from __future__ import annotations

import os
from pathlib import Path

import pytest
import pytest_socket
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.network_policy import golden_offline_enabled


@pytest.fixture
def poison_dotenv_directory(tmp_path: Path) -> Path:
    (tmp_path / ".env").write_text(
        "\n".join(
            (
                "APP_ENV=production",
                "REDIS_HOST=poison-dotenv.invalid",
                "MODEL_API_KEY=poison-dotenv-model-key",
                "QWEN_API_KEY=poison-dotenv-qwen-key",
            )
        ),
        encoding="utf-8",
    )
    isolated_cwd = tmp_path / "without-dotenv"
    isolated_cwd.mkdir()
    return isolated_cwd


@pytest.fixture
def isolated_runtime_environment(monkeypatch) -> dict[str, str]:
    """Provide deterministic test-only runtime config without inheriting host credentials."""
    runtime_values = {
        "APP_ENV": "test",
        "DATABASE_URL": "sqlite:///:memory:",
        "JWT_SECRET_KEY": "test-cli-jwt-secret-" + "j" * 32,
        "ALERT_WEBHOOK_TOKEN": "test-cli-alert-token-" + "a" * 32,
        "CODEAGENT_CONFIRMATION_SECRET": "test-cli-confirmation-secret-" + "c" * 32,
        "AUTH_BOOTSTRAP_ENABLED": "false",
        "REDIS_HOST": "test-redis.invalid",
        "MODEL_PROVIDER": "",
        "MODEL_API_KEY": "",
        "MODEL_BASE_URL": "",
        "QWEN_API_KEY": "",
        "QWEN_BASE_URL": "",
        "LOG_QUERY_ENDPOINT": "",
        "LOG_QUERY_API_KEY": "",
        "TICKET_QUERY_ENDPOINT": "",
        "TICKET_QUERY_API_KEY": "",
        "APPROVAL_BASE_URL": "",
        "APPROVAL_API_KEY": "",
        "RAG_NODE_ENABLED": "false",
        "RAG_NODE_BASE_URL": "",
    }
    for name, value in runtime_values.items():
        monkeypatch.setenv(name, value)

    environment = {
        name: os.environ[name]
        for name in (
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "COMSPEC",
            "PATHEXT",
            "PYTHONHOME",
            "CODEAGENT_GOLDEN_OFFLINE",
        )
        if name in os.environ
    }
    environment.update(runtime_values)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return environment


@pytest.fixture
def unshadowed_runtime_environment(
    isolated_runtime_environment,
) -> dict[str, str]:
    """Remove values that must come from defaults or the subprocess cwd dotenv."""
    environment = dict(isolated_runtime_environment)
    for name in ("APP_ENV", "REDIS_HOST", "MODEL_API_KEY", "QWEN_API_KEY"):
        environment.pop(name, None)
    return environment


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
            _env_file=None,
            app_env="test",
            database_url_override="sqlite:///:memory:",
            jwt_secret_key="test-runtime-jwt-secret-" + "j" * 32,
            alert_webhook_token="test-runtime-alert-token-" + "a" * 32,
            codeagent_confirmation_secret="test-runtime-confirmation-secret-" + "c" * 32,
            readonly_database_url="",
            redis_host="test-redis.invalid",
            log_query_endpoint="",
            log_query_api_key="",
            ticket_query_endpoint="",
            ticket_query_api_key="",
            approval_base_url="",
            approval_api_key="",
            rag_node_enabled=False,
            rag_node_base_url="",
            model_provider="",
            model_api_key="",
            model_base_url="",
            qwen_api_key="",
            qwen_base_url="",
            rbac_enforced=False,
            codeagent_sandbox_backend="local",
            codeagent_sandbox_write_enabled=False,
            codeagent_sandbox_execution_enabled=False,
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
