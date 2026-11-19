from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_socket
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.core.network_policy import golden_offline_enabled


@pytest.fixture(scope="session")
def postgres_test_admin_engine():
    value = os.getenv("VIBE_TEST_POSTGRES_URL", "").strip()
    if not value:
        pytest.fail("Set VIBE_TEST_POSTGRES_URL to a dedicated local PostgreSQL test database.")
    url = make_url(value)
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or not (url.database or "").startswith(("codeagent_test", "durable_test_"))
        or url.query
    ):
        pytest.fail("Use a loopback PostgreSQL database named codeagent_test* or durable_test_* without URL options.")
    url = url.set(drivername="postgresql+psycopg")
    engine = create_engine(url, connect_args={"connect_timeout": 5})
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def postgres_test_url_factory(postgres_test_admin_engine):
    schemas: list[str] = []

    def create_schema_url() -> str:
        schema = f"codeagent_test_{uuid4().hex}"
        with postgres_test_admin_engine.begin() as connection:
            connection.execute(CreateSchema(schema))
        schemas.append(schema)
        url = postgres_test_admin_engine.url.update_query_dict({
            "connect_timeout": "5",
            "options": f"-csearch_path={schema} -cstatement_timeout=20000 -clock_timeout=8000",
        })
        return url.render_as_string(hide_password=False)

    try:
        yield create_schema_url
    finally:
        for schema in schemas:
            with postgres_test_admin_engine.begin() as connection:
                connection.exec_driver_sql("SET LOCAL lock_timeout = '8s'")
                connection.execute(DropSchema(schema, cascade=True))


@pytest.fixture
def postgres_test_url(postgres_test_url_factory):
    return postgres_test_url_factory()


@pytest.fixture
def postgres_test_engine(postgres_test_url):
    engine = create_engine(postgres_test_url)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def postgres_test_session(postgres_test_engine):
    from app.db import models  # noqa: F401
    from app.db.base import Base

    Base.metadata.create_all(postgres_test_engine)
    with Session(postgres_test_engine, autoflush=False) as session:
        yield session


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
def isolated_runtime_environment(monkeypatch, postgres_test_url) -> dict[str, str]:
    """提供确定的测试运行配置，避免继承宿主机凭据。"""
    runtime_values = {
        "APP_ENV": "test",
        "DATABASE_URL": postgres_test_url,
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
    """移除应由默认值或子进程工作目录中的 dotenv 提供的配置项。"""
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
def make_test_runtime(postgres_test_url_factory):
    """创建使用专用 PostgreSQL schema 的测试运行时。"""
    from app.core.config import Settings
    from app.core.runtime import RuntimeResources

    runtimes: list[RuntimeResources] = []

    def _make(settings: Settings | None = None) -> RuntimeResources:
        postgres_test_url = postgres_test_url_factory()
        engine = create_engine(postgres_test_url)
        active_settings = settings or Settings(
            _env_file=None,
            app_env="test",
            database_url_override=postgres_test_url,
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
    """为直接调用服务函数的测试绑定显式进程资源。"""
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
    """离线 Golden 测试尝试打开套接字时，立即使 pytest 进程中的该操作失败。"""
    if not golden_offline_enabled():
        yield
        return

    pytest_socket.disable_socket(allow_unix_socket=True)
    try:
        yield
    finally:
        pytest_socket.enable_socket()
