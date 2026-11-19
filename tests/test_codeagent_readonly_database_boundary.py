from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.core.config import Settings
from app.core.runtime import bind_runtime, create_runtime_resources
from app.services import codeagent_tool_runtime, codeagent_tools
from app.services.codeagent_tool_runtime import (
    _apply_readonly_transaction,
    execute_readonly_sql,
)
from app.services.codeagent_tools import SqlToolPolicy, SqlValidationResult


def _permissive_policy(table: str = "user_accounts") -> SqlToolPolicy:
    return SqlToolPolicy(
        allowed_tables=[table],
        blocked_tables=[],
        allowed_fields={table: ["id"]},
        blocked_fields={},
        masked_fields={},
        allow_select_star_tables=[],
    )


def _hardened_production_settings(**overrides) -> Settings:
    values = {
        "app_env": "production",
        "postgres_password": "prod-postgres-password",
        "jwt_secret_key": "x" * 32,
        "alert_webhook_token": "y" * 32,
        "codeagent_confirmation_secret": "c" * 32,
        "auth_bootstrap_enabled": False,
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


def test_postgres_readonly_boundary_limits_settings_to_the_transaction(postgres_test_engine) -> None:
    with postgres_test_engine.connect() as connection:
        with connection.begin():
            original_readonly = connection.exec_driver_sql("SHOW transaction_read_only").scalar_one()
            original_timeout = connection.exec_driver_sql("SHOW statement_timeout").scalar_one()

        with connection.begin():
            _apply_readonly_transaction(connection, Settings(_env_file=None, readonly_sql_timeout_seconds=7))

            assert connection.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
            assert connection.exec_driver_sql("SHOW statement_timeout").scalar_one() == "7s"

        with connection.begin():
            assert connection.exec_driver_sql("SHOW transaction_read_only").scalar_one() == original_readonly
            assert connection.exec_driver_sql("SHOW statement_timeout").scalar_one() == original_timeout


def test_readonly_transaction_rejects_a_non_postgresql_connection() -> None:
    connection = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))

    with pytest.raises(RuntimeError, match="requires PostgreSQL"):
        _apply_readonly_transaction(connection, Settings(_env_file=None))


@pytest.mark.parametrize("readonly_dsn", ["mysql://readonly@mysql/database", "invalid-dsn"])
def test_readonly_sql_validation_blocks_an_unsupported_configured_dsn(
    monkeypatch: pytest.MonkeyPatch,
    readonly_dsn: str,
) -> None:
    settings = Settings(_env_file=None).model_copy(update={"readonly_database_url": readonly_dsn})
    monkeypatch.setattr(codeagent_tools, "get_runtime", lambda: SimpleNamespace(settings=settings))

    validation = codeagent_tools.validate_readonly_sql(
        "SELECT id FROM user_accounts",
        policy=_permissive_policy(),
    )

    assert validation.allowed is False
    assert "READONLY_DATABASE_URL must be a PostgreSQL DSN." in validation.reasons


def test_production_rejects_reusing_primary_database_role_for_readonly_sql() -> None:
    primary_dsn = "postgresql+psycopg://codeagent:prod-postgres-password@postgres:5432/codeagent"
    settings = _hardened_production_settings(
        database_url_override=primary_dsn,
        readonly_database_url=primary_dsn,
    )

    with pytest.raises(RuntimeError, match="dedicated readonly database role"):
        settings.validate_production_safety()


def test_production_rejects_primary_role_even_when_readonly_host_uses_an_alias() -> None:
    settings = _hardened_production_settings(
        database_url_override=(
            "postgresql+psycopg://codeagent:prod-postgres-password@postgres:5432/codeagent"
        ),
        readonly_database_url=(
            "postgresql+psycopg://codeagent:another-password@postgres-replica:5432/codeagent"
        ),
    )

    with pytest.raises(RuntimeError, match="dedicated readonly database role"):
        settings.validate_production_safety()


def test_database_readonly_transaction_blocks_dml_even_if_validator_is_bypassed(
    monkeypatch: pytest.MonkeyPatch,
    postgres_test_engine,
    postgres_test_url,
) -> None:
    with postgres_test_engine.begin() as connection:
        schema = connection.scalar(text("SELECT current_schema()"))
        connection.execute(text("CREATE TABLE user_accounts (id integer PRIMARY KEY)"))
        connection.execute(text("INSERT INTO user_accounts (id) VALUES (1)"))
    table = f"{schema}.user_accounts"

    monkeypatch.setattr(
        codeagent_tool_runtime,
        "validate_readonly_sql",
        lambda sql, max_rows, policy: SqlValidationResult(
            allowed=True,
            normalized_sql=f"DELETE FROM {table}",
            risk_level="low",
            reasons=[],
            enforced_controls=[],
            tables=[table],
            selected_fields=["id"],
            effective_max_rows=1,
            policy_violations=[],
        ),
    )

    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url_override=postgres_test_url,
        readonly_database_url=postgres_test_url,
        readonly_sql_timeout_seconds=3,
    )
    runtime = create_runtime_resources(settings)
    try:
        with bind_runtime(runtime):
            result = execute_readonly_sql(
                f"SELECT id FROM {table}",
                max_rows=1,
                settings=settings,
                policy=_permissive_policy(table),
            )
    finally:
        runtime.close()

    assert result.status == "failed"
    assert "read-only transaction" in result.summary
    with postgres_test_engine.connect() as connection:
        assert connection.scalar(text("SELECT id FROM user_accounts")) == 1
