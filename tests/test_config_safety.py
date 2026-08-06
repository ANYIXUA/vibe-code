from pathlib import Path

import pytest

from app.core.config import Settings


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
    for setting in required:
        assert compose.count(setting) == 2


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
    for setting in required:
        assert compose.count(setting) == 2


def _hardened_production_settings(**overrides) -> Settings:
    values = {
        "app_env": "production",
        "postgres_password": "prod-postgres-password",
        "jwt_secret_key": "x" * 32,
        "alert_webhook_token": "y" * 32,
        "codeagent_confirmation_secret": "c" * 32,
        "auth_demo_username": "disabled-admin",
        "auth_demo_password": "disabled-password",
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


def test_production_rejects_default_secrets() -> None:
    settings = Settings(
        app_env="production",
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
    assert "JWT_SECRET_KEY must be changed for production." in error
    assert "POSTGRES_PASSWORD must be changed for production." in error
    assert "Default demo auth credentials are not allowed in production." in error
    assert "ALERT_WEBHOOK_TOKEN must be changed for production." in error
    assert "CODEAGENT_CONFIRMATION_SECRET must be changed for production." in error
    assert "READONLY_DATABASE_URL must be set for production readonly SQL execution." in error


def test_production_accepts_hardened_secrets_with_generic_model_credentials() -> None:
    settings = Settings(
        app_env="production",
        postgres_password="prod-postgres-password",
        jwt_secret_key="x" * 32,
        alert_webhook_token="y" * 32,
        codeagent_confirmation_secret="c" * 32,
        auth_demo_username="disabled-admin",
        auth_demo_password="disabled-password",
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
        auth_demo_username="disabled-admin",
        auth_demo_password="disabled-password",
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
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./codeagent-dev.db")

    settings = Settings()

    assert settings.database_url == "sqlite:///./codeagent-dev.db"
    assert settings.should_auto_init_db is True


def test_readonly_sql_settings_have_safe_defaults() -> None:
    settings = Settings(readonly_database_url="sqlite:///readonly.db", readonly_sql_max_rows=25)

    assert settings.readonly_database_url == "sqlite:///readonly.db"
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
        auth_demo_username="disabled-admin",
        auth_demo_password="disabled-password",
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
