from pathlib import Path
import runpy
import re
from hashlib import sha256
from types import SimpleNamespace

import pytest
import yaml
from sqlalchemy.engine import make_url

from app.core import config as config_module
from app.core.config import Settings


def _hardened_runtime_settings(**overrides) -> Settings:
    values = {
        "app_env": "test",
        "database_url_override": "postgresql+psycopg://app:runtime-test-password@unused/test",
        "jwt_secret_key": "j" * 48,
        "alert_webhook_token": "a" * 48,
        "codeagent_confirmation_secret": "c" * 48,
        "auth_bootstrap_enabled": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_sensitive_settings_have_no_operational_defaults(monkeypatch) -> None:
    for name in (
        "POSTGRES_PASSWORD",
        "JWT_SECRET_KEY",
        "ALERT_WEBHOOK_TOKEN",
        "CODEAGENT_CONFIRMATION_SECRET",
        "AUTH_BOOTSTRAP_ENABLED",
        "AUTH_BOOTSTRAP_USERNAME",
        "AUTH_BOOTSTRAP_PASSWORD",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)

    assert settings.postgres_password == ""
    assert settings.jwt_secret_key == ""
    assert settings.alert_webhook_token == ""
    assert settings.codeagent_confirmation_secret == ""
    assert settings.auth_bootstrap_enabled is False
    assert settings.auth_bootstrap_username == ""
    assert settings.auth_bootstrap_password == ""


def test_extended_agent_model_budgets_keep_environment_overrides(monkeypatch) -> None:
    monkeypatch.delenv("CODEAGENT_AGENT_CONTEXT_BUDGET_TOKENS", raising=False)
    monkeypatch.delenv("MODEL_MAX_OUTPUT_TOKENS", raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.codeagent_agent_context_budget_tokens == 20000
    assert defaults.model_max_output_tokens == 8192
    monkeypatch.setenv("CODEAGENT_AGENT_CONTEXT_BUDGET_TOKENS", "8000")
    monkeypatch.setenv("MODEL_MAX_OUTPUT_TOKENS", "4096")
    overridden = Settings(_env_file=None)
    assert overridden.codeagent_agent_context_budget_tokens == 8000
    assert overridden.model_max_output_tokens == 4096


@pytest.mark.parametrize(
    ("field_name", "environment_name", "unsafe_value"),
    (
        ("jwt_secret_key", "JWT_SECRET_KEY", ""),
        ("jwt_secret_key", "JWT_SECRET_KEY", "change-me-in-production"),
        ("jwt_secret_key", "JWT_SECRET_KEY", "x" * 31),
        ("alert_webhook_token", "ALERT_WEBHOOK_TOKEN", ""),
        ("alert_webhook_token", "ALERT_WEBHOOK_TOKEN", "local-alertmanager-token"),
        ("alert_webhook_token", "ALERT_WEBHOOK_TOKEN", "x" * 31),
        ("codeagent_confirmation_secret", "CODEAGENT_CONFIRMATION_SECRET", ""),
        (
            "codeagent_confirmation_secret",
            "CODEAGENT_CONFIRMATION_SECRET",
            "local-codeagent-confirmation-secret",
        ),
        ("codeagent_confirmation_secret", "CODEAGENT_CONFIRMATION_SECRET", "x" * 31),
    ),
)
def test_runtime_validation_rejects_missing_placeholder_and_short_secrets(
    field_name: str,
    environment_name: str,
    unsafe_value: str,
) -> None:
    settings = _hardened_runtime_settings(**{field_name: unsafe_value})

    with pytest.raises(RuntimeError, match=environment_name):
        settings.validate_runtime_security()


def test_runtime_validation_rejects_missing_and_placeholder_server_database_password() -> None:
    for password in ("", " ", "x", "codeagent", "replace-with-strong-postgres-password"):
        settings = _hardened_runtime_settings(
            database_url_override="",
            postgres_password=password,
        )

        with pytest.raises(RuntimeError, match="POSTGRES_PASSWORD"):
            settings.validate_runtime_security()


@pytest.mark.parametrize("password", (" ", "x"))
def test_primary_database_url_rejects_blank_and_short_password(password: str) -> None:
    settings = _hardened_runtime_settings(
        database_url_override=(
            f"postgresql+psycopg://app:{password}@postgres:5432/codeagent"
        )
    )

    with pytest.raises(RuntimeError, match="DATABASE_URL") as exc_info:
        settings.validate_runtime_security()

    if password.strip():
        assert password.strip() not in str(exc_info.value)


def test_component_database_password_is_url_encoded_before_validation() -> None:
    settings = _hardened_runtime_settings(
        database_url_override="",
        postgres_password="valid@strong/passphrase",
    )

    settings.validate_database_security()
    assert make_url(settings.database_url).password == "valid@strong/passphrase"


@pytest.mark.parametrize("password", ("", " ", "x", "codeagent"))
def test_production_readonly_database_rejects_missing_short_and_placeholder_password(
    password: str,
) -> None:
    settings = _hardened_production_settings(
        readonly_database_url=(
            f"postgresql+psycopg://readonly:{password}@postgres:5432/codeagent"
        )
    )

    with pytest.raises(RuntimeError, match="READONLY_DATABASE_URL") as exc_info:
        settings.validate_runtime_security()

    if password.strip():
        assert password.strip() not in str(exc_info.value)


def test_load_database_settings_validates_before_returning(monkeypatch) -> None:
    events: list[str] = []

    class FakeSettings:
        def validate_database_security(self) -> None:
            events.append("validate")

    settings = FakeSettings()
    monkeypatch.setattr(
        config_module,
        "load_settings",
        lambda: events.append("load") or settings,
    )

    assert config_module.load_database_settings() is settings
    assert events == ["load", "validate"]


@pytest.mark.parametrize("offline", (True, False))
def test_alembic_validation_failure_prevents_engine_and_context_configuration(
    monkeypatch,
    offline: bool,
) -> None:
    from alembic import context as alembic_context
    import sqlalchemy

    events: list[str] = []

    class ExpectedValidationFailure(RuntimeError):
        pass

    class FakeSettings:
        def validate_database_security(self) -> None:
            events.append("validate")
            raise ExpectedValidationFailure()

    monkeypatch.setattr(
        config_module,
        "load_settings",
        lambda: events.append("load") or FakeSettings(),
    )
    monkeypatch.setattr(
        alembic_context,
        "config",
        SimpleNamespace(config_file_name=None),
        raising=False,
    )
    monkeypatch.setattr(alembic_context, "is_offline_mode", lambda: offline)
    monkeypatch.setattr(
        alembic_context,
        "configure",
        lambda **kwargs: events.append("configure"),
    )
    monkeypatch.setattr(
        sqlalchemy,
        "engine_from_config",
        lambda *args, **kwargs: events.append("engine") or object(),
    )

    with pytest.raises(ExpectedValidationFailure):
        runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "alembic/env.py"),
            run_name="alembic_env_order_test",
        )

    assert events == ["load", "validate"]


def test_runtime_validation_requires_strong_credentials_when_bootstrap_is_enabled() -> None:
    settings = _hardened_runtime_settings(
        auth_bootstrap_enabled=True,
        auth_bootstrap_username="",
        auth_bootstrap_password="replace-with-bootstrap-password",
    )

    with pytest.raises(RuntimeError) as exc_info:
        settings.validate_runtime_security()

    error = str(exc_info.value)
    assert "AUTH_BOOTSTRAP_USERNAME" in error
    assert "AUTH_BOOTSTRAP_PASSWORD" in error
    assert settings.auth_bootstrap_password not in error


def test_load_settings_returns_fresh_environment_state(monkeypatch) -> None:
    monkeypatch.setenv("JWT_SECRET_KEY", "a" * 48)
    first = config_module.load_settings()
    monkeypatch.setenv("JWT_SECRET_KEY", "b" * 48)
    second = config_module.load_settings()

    assert first is not second
    assert first.jwt_secret_key == "a" * 48
    assert second.jwt_secret_key == "b" * 48


def test_examples_compose_readme_and_console_source_have_no_default_credentials() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    text = "\n".join(
        (repo_root / name).read_text(encoding="utf-8")
        for name in (
            ".env.example",
            ".env.production.example",
            "docker-compose.yml",
            "README.md",
            "frontend/console/src/App.jsx",
            "ops/monitoring/alertmanager/alertmanager.yml",
        )
    )
    for forbidden in (
        "change-me-in-production",
        "local-alertmanager-token",
        "local-codeagent-confirmation-secret",
        "POSTGRES_PASSWORD:-codeagent",
        "GRAFANA_ADMIN_USER:-admin",
        "GRAFANA_ADMIN_PASSWORD:-admin",
    ):
        assert forbidden not in text

    # 通过摘要识别已知弱凭据字面量，避免公开其明文。
    candidates = re.split(r"[\s\"'`=,:{}\[\]()<>]+", text)
    assert all(sha256(value.lstrip("-").encode()).hexdigest()
               != "ac0e7d037817094e9e0b4441f9bae3209d67b02fa484917065f71b16109a1a78" for value in candidates)

    compose = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    for required_name in (
        "POSTGRES_PASSWORD",
        "JWT_SECRET_KEY",
        "ALERT_WEBHOOK_TOKEN",
        "CODEAGENT_CONFIRMATION_SECRET",
        "GRAFANA_ADMIN_USER",
        "GRAFANA_ADMIN_PASSWORD",
    ):
        assert f"${{{required_name}:?" in compose


def test_compose_passes_rag_node_settings_to_api_and_worker() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    compose = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    required = (
        "RAG_NODE_ENABLED: ${RAG_NODE_ENABLED:-false}",
        "RAG_NODE_BASE_URL: ${RAG_NODE_BASE_URL:-}",
        "RAG_NODE_TIMEOUT_SECONDS: ${RAG_NODE_TIMEOUT_SECONDS:-30}",
        "RAG_NODE_TOP_K: ${RAG_NODE_TOP_K:-5}",
        "RAG_NODE_TENANT_ID: ${RAG_NODE_TENANT_ID:-default}",
        "RAG_NODE_PERMISSION_TAGS: ${RAG_NODE_PERMISSION_TAGS:-public}",
        "RAG_NODE_FAIL_OPEN: ${RAG_NODE_FAIL_OPEN:-true}",
    )
    services = yaml.safe_load(compose)["services"]
    for name in ("api", "worker"):
        for setting in required:
            key, value = setting.split(": ", 1)
            assert services[name]["environment"][key] == value


def test_compose_passes_database_pool_settings_to_api_and_worker() -> None:
    compose = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(
        encoding="utf-8"
    )
    required = (
        "DB_POOL_SIZE: ${DB_POOL_SIZE:-5}",
        "DB_MAX_OVERFLOW: ${DB_MAX_OVERFLOW:-10}",
        "DB_POOL_TIMEOUT_SECONDS: ${DB_POOL_TIMEOUT_SECONDS:-30}",
        "DB_POOL_RECYCLE_SECONDS: ${DB_POOL_RECYCLE_SECONDS:-1800}",
        "DB_POOL_PRE_PING: ${DB_POOL_PRE_PING:-true}",
    )
    services = yaml.safe_load(compose)["services"]
    for name in ("api", "worker"):
        for setting in required:
            key, value = setting.split(": ", 1)
            assert services[name]["environment"][key] == value


def test_rag_node_timeout_default_covers_the_live_rerank_path(monkeypatch) -> None:
    monkeypatch.delenv("RAG_NODE_TIMEOUT_SECONDS", raising=False)

    assert Settings(_env_file=None).rag_node_timeout_seconds == 30


def test_sandbox_provider_settings_have_safe_transfer_and_lifecycle_defaults(
    monkeypatch,
) -> None:
    for name in (
        "CODEAGENT_SANDBOX_IDLE_TTL_SECONDS",
        "CODEAGENT_SANDBOX_TRANSFER_CHUNK_BYTES",
        "CODEAGENT_SANDBOX_SKILLS_ROOT",
        "CODEAGENT_SANDBOX_WORKSPACE_POOL_ROOT",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = Settings(_env_file=None)

    assert settings.codeagent_sandbox_idle_ttl_seconds == 300
    assert settings.codeagent_sandbox_transfer_chunk_bytes == 16384
    assert settings.codeagent_sandbox_skills_root == ""
    assert settings.codeagent_sandbox_workspace_pool_root == ".codeagent-sandboxes"
    assert settings.codeagent_sandbox_timeout_seconds == 60
    assert (
        settings.codeagent_mcp_call_timeout_seconds
        >= settings.codeagent_sandbox_timeout_seconds + 15
    )


def test_enabled_sandbox_rejects_outer_mcp_timeout_without_cleanup_margin() -> None:
    with pytest.raises(ValueError, match="MCP call timeout"):
        Settings(
            _env_file=None,
            codeagent_sandbox_execution_enabled=True,
            codeagent_sandbox_timeout_seconds=80,
            codeagent_mcp_call_timeout_seconds=90,
        )


def test_docker_sandbox_rejects_root_container_identity() -> None:
    with pytest.raises(ValueError, match="non-root numeric UID:GID"):
        Settings(
            _env_file=None,
            codeagent_sandbox_backend="docker",
            codeagent_sandbox_user="0:0",
        )


def test_compose_passes_sandbox_provider_settings_to_api_and_worker() -> None:
    compose = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(
        encoding="utf-8"
    )
    required = (
        "CODEAGENT_SANDBOX_IDLE_TTL_SECONDS: ${CODEAGENT_SANDBOX_IDLE_TTL_SECONDS:-300}",
        "CODEAGENT_SANDBOX_TRANSFER_CHUNK_BYTES: ${CODEAGENT_SANDBOX_TRANSFER_CHUNK_BYTES:-16384}",
        "CODEAGENT_SANDBOX_SKILLS_ROOT: ${CODEAGENT_SANDBOX_SKILLS_ROOT:-}",
        "CODEAGENT_SANDBOX_WORKSPACE_POOL_ROOT: ${CODEAGENT_SANDBOX_WORKSPACE_POOL_ROOT:-.codeagent-sandboxes}",
    )
    services = yaml.safe_load(compose)["services"]
    for name in ("api", "worker"):
        for setting in required:
            key, value = setting.split(": ", 1)
            assert services[name]["environment"][key] == value


def _hardened_production_settings(**overrides) -> Settings:
    values = {
        "app_env": "production",
        "postgres_password": "prod-postgres-password",
        "jwt_secret_key": "x" * 32,
        "alert_webhook_token": "y" * 32,
        "codeagent_confirmation_secret": "c" * 32,
        "auth_bootstrap_enabled": False,
        "readonly_database_url": (
            "postgresql+psycopg://readonly:readonly-pass@postgres:5432/codeagent"
        ),
        "model_api_key": "production-model-token",
        "qwen_api_key": "",
        "qwen_enable_intent_router": False,
        "qwen_enable_query_rewrite": False,
        "qwen_enable_writer": False,
        "qwen_enable_code_analyst": False,
        "qwen_enable_reviewer": False,
        "qwen_enable_text2sql": False,
    }
    values.update(overrides)
    return Settings(**values)


def test_production_rejects_missing_runtime_secrets() -> None:
    settings = Settings(
        _env_file=None,
        app_env="production",
        database_url_override="",
        postgres_password="",
        jwt_secret_key="",
        alert_webhook_token="",
        codeagent_confirmation_secret="",
        readonly_database_url="",
        model_api_key="",
        qwen_api_key="",
        qwen_enable_intent_router=False,
        qwen_enable_query_rewrite=False,
        qwen_enable_writer=False,
        qwen_enable_code_analyst=False,
        qwen_enable_reviewer=False,
        qwen_enable_text2sql=False,
    )

    with pytest.raises(RuntimeError) as exc_info:
        settings.validate_production_safety()

    error = str(exc_info.value)
    assert "JWT_SECRET_KEY must be set." in error
    assert "POSTGRES_PASSWORD" in error
    assert "ALERT_WEBHOOK_TOKEN must be set." in error
    assert "CODEAGENT_CONFIRMATION_SECRET must be set." in error
    assert "READONLY_DATABASE_URL must be set for production readonly SQL execution." in error


def test_production_accepts_hardened_secrets_with_generic_model_credentials() -> None:
    settings = Settings(
        app_env="production",
        postgres_password="prod-postgres-password",
        jwt_secret_key="x" * 32,
        alert_webhook_token="y" * 32,
        codeagent_confirmation_secret="c" * 32,
        auth_bootstrap_enabled=False,
        readonly_database_url="postgresql+psycopg://readonly:readonly-pass@postgres:5432/codeagent",
        model_api_key="production-model-token",
        qwen_api_key="",
        qwen_enable_intent_router=False,
        qwen_enable_query_rewrite=False,
        qwen_enable_writer=False,
        qwen_enable_code_analyst=False,
        qwen_enable_reviewer=False,
        qwen_enable_text2sql=False,
    )

    settings.validate_production_safety()


def test_production_accepts_generic_model_api_key_for_vllm() -> None:
    settings = Settings(
        app_env="production",
        postgres_password="prod-postgres-password",
        jwt_secret_key="x" * 32,
        alert_webhook_token="y" * 32,
        codeagent_confirmation_secret="c" * 32,
        auth_bootstrap_enabled=False,
        model_provider="vllm",
        model_api_key="local-vllm-token",
        model_base_url="http://model-host:8000/v1",
        model_chat_model="Qwen/Qwen3-8B-Instruct",
        readonly_database_url="postgresql+psycopg://readonly:readonly-pass@postgres:5432/codeagent",
        qwen_api_key="",
        qwen_enable_writer=True,
    )

    settings.validate_production_safety()


def test_database_url_can_be_overridden_for_local_sandbox(monkeypatch) -> None:
    database_url = "postgresql+psycopg://app:runtime-test-password@localhost/codeagent_dev"
    monkeypatch.setenv("DATABASE_URL", database_url)

    settings = Settings()

    assert settings.database_url == database_url


@pytest.mark.parametrize(("field", "label"), [
    ("database_url_override", "DATABASE_URL"),
    ("readonly_database_url", "READONLY_DATABASE_URL"),
])
def test_runtime_rejects_non_postgres_database_urls(field, label):
    settings = _hardened_runtime_settings(**{field: "mysql+pymysql://app:runtime-test-password@unused/test"})

    with pytest.raises(RuntimeError, match=f"{label} must use PostgreSQL"):
        settings.validate_runtime_security()


def test_readonly_sql_settings_have_safe_defaults() -> None:
    database_url = "postgresql+psycopg://readonly:runtime-test-password@unused/test"
    settings = Settings(readonly_database_url=database_url, readonly_sql_max_rows=25)

    assert settings.readonly_database_url == database_url
    assert settings.readonly_sql_timeout_seconds == 5
    assert settings.readonly_sql_max_rows == 25
    assert settings.sql_tool_policy_path == "config/sql_tool_policy.json"


def test_production_dynamic_runtime_requires_model_credentials() -> None:
    settings = Settings(
        app_env="production",
        postgres_password="prod-postgres-password",
        jwt_secret_key="x" * 32,
        alert_webhook_token="y" * 32,
        codeagent_confirmation_secret="c" * 32,
        auth_bootstrap_enabled=False,
        readonly_database_url="postgresql+psycopg://readonly:pass@postgres/codeagent",
        model_api_key="",
        qwen_api_key="",
        qwen_enable_intent_router=False,
        qwen_enable_writer=False,
    )

    with pytest.raises(RuntimeError, match="dynamic Agent Runtime"):
        settings.validate_production_safety()


def test_production_sandbox_mutation_rejects_local_backend() -> None:
    settings = _hardened_production_settings(
        codeagent_sandbox_write_enabled=True,
        codeagent_sandbox_backend="local",
        codeagent_sandbox_workspace_isolated=True,
    )

    with pytest.raises(RuntimeError, match="require the docker backend"):
        settings.validate_production_safety()


def test_production_sandbox_mutation_requires_isolated_task_workspace() -> None:
    settings = _hardened_production_settings(
        codeagent_sandbox_execution_enabled=True,
        codeagent_sandbox_backend="docker",
        codeagent_sandbox_workspace_isolated=False,
    )

    with pytest.raises(RuntimeError, match="isolated task workspace"):
        settings.validate_production_safety()


def test_production_sandbox_mutation_accepts_docker_with_isolated_workspace() -> None:
    settings = _hardened_production_settings(
        codeagent_sandbox_write_enabled=True,
        codeagent_sandbox_execution_enabled=True,
        codeagent_sandbox_backend="docker",
        codeagent_sandbox_workspace_isolated=True,
    )

    settings.validate_production_safety()
