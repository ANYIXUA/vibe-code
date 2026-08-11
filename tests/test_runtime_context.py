from __future__ import annotations

import asyncio
import importlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

import app.core.runtime as runtime_module
from app.services import model_gateway, task_queue
from app.core.config import Settings
from app.core.runtime import (
    RuntimeContextNotBound,
    RuntimeResources,
    bind_runtime,
    create_database_engine,
    get_runtime,
)
from app.db.session import get_db


def test_importing_main_does_not_construct_or_validate_runtime(monkeypatch) -> None:
    monkeypatch.setattr(runtime_module, "create_runtime_resources", pytest.fail)

    module = importlib.reload(importlib.import_module("app.main"))

    assert callable(module.create_app)


def test_runtime_entrypoints_do_not_import_get_settings_or_sessionlocal() -> None:
    for path in ("app/main.py", "app/workers/codeagent_worker.py", "app/db/session.py"):
        source = Path(path).read_text(encoding="utf-8")
        assert "get_settings" not in source
        assert "SessionLocal" not in source


def test_mcp_stdio_entrypoint_binds_and_closes_its_runtime(monkeypatch) -> None:
    from app.mcp import codeagent_server

    events: list[str] = []
    resources = SimpleNamespace(
        settings=Settings(
            database_url_override="sqlite:///:memory:",
            jwt_secret_key="j" * 48,
            alert_webhook_token="a" * 48,
            codeagent_confirmation_secret="c" * 48,
        ),
        close=lambda: events.append("runtime_closed"),
    )

    async def run_server() -> None:
        assert get_runtime() is resources
        events.append("server_ran")

    monkeypatch.setattr(
        codeagent_server,
        "create_runtime_resources",
        lambda settings: resources,
        raising=False,
    )
    monkeypatch.setattr(codeagent_server, "load_settings", lambda: resources.settings)
    monkeypatch.setattr(codeagent_server, "run_stdio_server", run_server)
    monkeypatch.setattr(
        codeagent_server,
        "close_sandbox_tool_executor",
        lambda: events.append("sandbox_closed"),
        raising=False,
    )

    codeagent_server.main([])

    assert events == ["server_ran", "sandbox_closed", "runtime_closed"]


def test_mcp_list_tools_does_not_construct_runtime(monkeypatch, capsys) -> None:
    from app.mcp import codeagent_server

    monkeypatch.setattr(
        codeagent_server,
        "create_runtime_resources",
        pytest.fail,
        raising=False,
    )

    codeagent_server.main(["--list-tools"])

    assert "error_code_query" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("module_name", "entrypoint_name"),
    (
        ("app.cli.evaluate_rag", "main"),
        ("app.cli.evaluate_golden_scenarios", "run"),
    ),
)
def test_evaluation_cli_validates_settings_before_creating_runtime(
    monkeypatch,
    module_name: str,
    entrypoint_name: str,
) -> None:
    module = importlib.import_module(module_name)
    events: list[str] = []

    class ExpectedStop(RuntimeError):
        pass

    class FakeSettings:
        def validate_runtime_security(self) -> None:
            events.append("validate")

    settings = FakeSettings()
    monkeypatch.setattr(
        module,
        "load_settings",
        lambda: events.append("load") or settings,
        raising=False,
    )
    monkeypatch.setattr(
        module,
        "create_runtime_resources",
        lambda actual: (
            events.append("create")
            or (_ for _ in ()).throw(ExpectedStop())
        ),
    )
    if module_name.endswith("evaluate_rag"):
        monkeypatch.setattr(
            module,
            "parse_args",
            lambda: SimpleNamespace(
                cases="unused.json",
                top_k=1,
                gate=False,
                thresholds="unused.json",
                pretty=False,
            ),
        )
        invoke = getattr(module, entrypoint_name)
        invoke_args = ()
    else:
        monkeypatch.setattr(module, "install_offline_socket_guard", lambda: None)
        invoke = getattr(module, entrypoint_name)
        invoke_args = (
            [
                "--catalog",
                "unused.json",
                "--output-dir",
                "unused-output",
            ],
        )

    with pytest.raises(ExpectedStop):
        invoke(*invoke_args)

    assert events == ["load", "validate", "create"]


def test_default_test_runtime_ignores_host_environment(
    monkeypatch,
    make_test_runtime,
    poison_dotenv_directory,
) -> None:
    monkeypatch.chdir(poison_dotenv_directory)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("MODEL_API_KEY", "host-model-secret-must-not-enter-tests")
    monkeypatch.setenv("QWEN_API_KEY", "host-qwen-secret-must-not-enter-tests")
    monkeypatch.setenv("MODEL_BASE_URL", "https://host-model.invalid/v1")
    monkeypatch.setenv("REDIS_HOST", "host-redis.invalid")

    runtime = make_test_runtime()

    assert runtime.settings.app_env == "test"
    assert runtime.settings.model_api_key == ""
    assert runtime.settings.qwen_api_key == ""
    assert runtime.settings.model_base_url == ""
    assert runtime.settings.redis_host == "test-redis.invalid"


def test_isolated_subprocess_settings_ignore_poison_dotenv(
    isolated_runtime_environment,
    poison_dotenv_directory,
) -> None:
    assert not (poison_dotenv_directory / ".env").exists()
    assert (poison_dotenv_directory.parent / ".env").exists()
    script = (
        "import json; from app.core.config import load_settings; "
        "s = load_settings(); print(json.dumps({"
        "'app_env': s.app_env, 'redis_host': s.redis_host, "
        "'model_key_empty': not s.model_api_key, 'qwen_key_empty': not s.qwen_api_key}))"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        text=True,
        capture_output=True,
        check=True,
        env=isolated_runtime_environment,
        cwd=poison_dotenv_directory,
    )

    assert json.loads(completed.stdout) == {
        "app_env": "test",
        "redis_host": "test-redis.invalid",
        "model_key_empty": True,
        "qwen_key_empty": True,
    }


def test_subprocess_cwd_dotenv_isolation_has_an_unshadowed_positive_control(
    isolated_runtime_environment,
    poison_dotenv_directory,
) -> None:
    unshadowed_environment = dict(isolated_runtime_environment)
    for name in ("APP_ENV", "REDIS_HOST", "MODEL_API_KEY", "QWEN_API_KEY"):
        unshadowed_environment.pop(name, None)
    script = (
        "import json; from app.core.config import load_settings; "
        "s = load_settings(); print(json.dumps({"
        "'app_env': s.app_env, 'redis_host': s.redis_host, "
        "'model_api_key': s.model_api_key, 'qwen_api_key': s.qwen_api_key}))"
    )

    def read_settings(cwd: Path) -> dict[str, str]:
        completed = subprocess.run(
            [sys.executable, "-c", script],
            text=True,
            capture_output=True,
            check=True,
            env=unshadowed_environment,
            cwd=cwd,
        )
        return json.loads(completed.stdout)

    assert read_settings(poison_dotenv_directory) == {
        "app_env": "development",
        "redis_host": "redis",
        "model_api_key": "",
        "qwen_api_key": "",
    }
    assert read_settings(poison_dotenv_directory.parent) == {
        "app_env": "production",
        "redis_host": "poison-dotenv.invalid",
        "model_api_key": "poison-dotenv-model-key",
        "qwen_api_key": "poison-dotenv-qwen-key",
    }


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

    assert "pool_size" not in calls
    assert "max_overflow" not in calls
    assert "pool_timeout" not in calls
    assert "pool_recycle" not in calls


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


def test_runtime_close_attempts_all_cleanup_when_each_resource_fails() -> None:
    cleanup_attempts: list[str] = []

    class FailingRedis:
        def close(self) -> None:
            cleanup_attempts.append("redis")
            raise RuntimeError("redis close failed")

    class FailingEngine:
        def __init__(self, name: str) -> None:
            self.name = name

        def dispose(self) -> None:
            cleanup_attempts.append(self.name)
            raise RuntimeError(f"{self.name} dispose failed")

    runtime = RuntimeResources(
        settings=Settings(),
        engine=FailingEngine("primary"),  # type: ignore[arg-type]
        session_factory=None,  # type: ignore[arg-type]
        redis_client=FailingRedis(),  # type: ignore[arg-type]
        model_gateway=None,  # type: ignore[arg-type]
        readonly_engine=FailingEngine("readonly"),  # type: ignore[arg-type]
    )

    with pytest.raises(RuntimeError, match="redis close failed"):
        runtime.close()

    assert cleanup_attempts == ["redis", "primary", "readonly"]


def test_mcp_clients_are_isolated_by_runtime_and_closed_once(make_test_runtime, monkeypatch) -> None:
    from app.services import codeagent_mcp_client

    created_clients: list[object] = []

    class RecordingMCPClient:
        def __init__(self, *, settings: Settings) -> None:
            self.settings = settings
            self.close_count = 0
            created_clients.append(self)

        def close(self) -> None:
            self.close_count += 1

    monkeypatch.setattr(codeagent_mcp_client, "_CodeAgentMCPClient", RecordingMCPClient)
    first_settings = Settings(
        _env_file=None,
        database_url_override="sqlite:///:memory:",
        codeagent_mcp_max_pending_calls=3,
    )
    second_settings = Settings(
        _env_file=None,
        database_url_override="sqlite:///:memory:",
        codeagent_mcp_max_pending_calls=7,
    )
    first_runtime = make_test_runtime(first_settings)
    second_runtime = make_test_runtime(second_settings)

    def get_first_runtime_client() -> object:
        with bind_runtime(first_runtime):
            return codeagent_mcp_client._get_codeagent_mcp_client()

    with ThreadPoolExecutor(max_workers=4) as executor:
        first_clients = list(executor.map(lambda _: get_first_runtime_client(), range(8)))

    first_client = first_clients[0]
    assert all(client is first_client for client in first_clients)
    assert len(created_clients) == 1
    assert first_client.settings is first_settings  # type: ignore[attr-defined]

    first_runtime.close()
    first_runtime.close()
    assert first_client.close_count == 1  # type: ignore[attr-defined]

    with bind_runtime(second_runtime):
        second_client = codeagent_mcp_client._get_codeagent_mcp_client()
        codeagent_mcp_client.close_codeagent_mcp_client()

    assert second_client is not first_client
    assert second_client.settings is second_settings  # type: ignore[attr-defined]
    assert second_client.close_count == 1  # type: ignore[attr-defined]

    second_runtime.close()
    second_runtime.close()
    assert second_client.close_count == 1  # type: ignore[attr-defined]


def test_runtime_creation_disposes_primary_engine_when_readonly_engine_creation_fails(monkeypatch) -> None:
    class TrackableEngine:
        disposed = False

        def dispose(self) -> None:
            self.disposed = True

    primary_engine = TrackableEngine()
    monkeypatch.setattr(
        runtime_module,
        "create_database_engine",
        lambda settings, readonly=False: (
            primary_engine if not readonly else (_ for _ in ()).throw(RuntimeError("readonly failed"))
        ),
    )

    with pytest.raises(RuntimeError, match="readonly failed"):
        runtime_module.create_runtime_resources(
            Settings(readonly_database_url="postgresql+psycopg://readonly:pass@db/app")
        )

    assert primary_engine.disposed is True


def test_runtime_creation_closes_created_resources_when_redis_creation_fails(monkeypatch) -> None:
    class TrackableEngine:
        def __init__(self) -> None:
            self.disposed = False

        def dispose(self) -> None:
            self.disposed = True

    primary_engine = TrackableEngine()
    readonly_engine = TrackableEngine()
    engines = iter([primary_engine, readonly_engine])
    monkeypatch.setattr(runtime_module, "create_database_engine", lambda settings, readonly=False: next(engines))
    monkeypatch.setattr(
        runtime_module.Redis,
        "from_url",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("redis failed")),
    )

    with pytest.raises(RuntimeError, match="redis failed"):
        runtime_module.create_runtime_resources(
            Settings(readonly_database_url="postgresql+psycopg://readonly:pass@db/app")
        )

    assert primary_engine.disposed is True
    assert readonly_engine.disposed is True


def test_runtime_creation_closes_redis_and_engines_when_model_creation_fails(monkeypatch) -> None:
    class TrackableEngine:
        def __init__(self) -> None:
            self.disposed = False

        def dispose(self) -> None:
            self.disposed = True

    class TrackableRedis:
        closed = False

        def close(self) -> None:
            self.closed = True

    primary_engine = TrackableEngine()
    readonly_engine = TrackableEngine()
    redis_client = TrackableRedis()
    engines = iter([primary_engine, readonly_engine])
    monkeypatch.setattr(runtime_module, "create_database_engine", lambda settings, readonly=False: next(engines))
    monkeypatch.setattr(runtime_module.Redis, "from_url", lambda *args, **kwargs: redis_client)
    monkeypatch.setattr(
        runtime_module,
        "ModelGateway",
        lambda settings: (_ for _ in ()).throw(RuntimeError("model failed")),
    )

    with pytest.raises(RuntimeError, match="model failed"):
        runtime_module.create_runtime_resources(
            Settings(readonly_database_url="postgresql+psycopg://readonly:pass@db/app")
        )

    assert redis_client.closed is True
    assert primary_engine.disposed is True
    assert readonly_engine.disposed is True


def test_runtime_bound_queue_and_model_defaults_never_read_global_settings() -> None:
    class RecordingRedis:
        def __init__(self) -> None:
            self.stream: str | None = None

        def xadd(self, stream: str, payload: dict[str, str]) -> str:
            self.stream = stream
            return "1-0"

    runtime_settings = Settings(
        database_url_override="sqlite:///:memory:",
        redis_codeagent_stream="bound-runtime-stream",
        model_provider="vllm",
        model_api_key="test-key",
        model_base_url="https://models.invalid/v1",
        model_chat_model="bound-chat-model",
    )
    redis_client = RecordingRedis()
    runtime = RuntimeResources(
        settings=runtime_settings,
        engine=None,  # type: ignore[arg-type]
        session_factory=None,  # type: ignore[arg-type]
        redis_client=redis_client,  # type: ignore[arg-type]
        model_gateway=None,  # type: ignore[arg-type]
        readonly_engine=None,
    )
    with bind_runtime(runtime):
        entry_id = task_queue.enqueue_codeagent_task("task-1")
        status = model_gateway.model_status()

    assert entry_id == "1-0"
    assert redis_client.stream == "bound-runtime-stream"
    assert status["model"] == "bound-chat-model"
