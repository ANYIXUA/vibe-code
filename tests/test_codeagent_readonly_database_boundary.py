from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.runtime import RuntimeResources, bind_runtime
from app.services import codeagent_tool_runtime
from app.services.codeagent_tool_runtime import (
    _apply_readonly_transaction,
    execute_readonly_sql,
)
from app.services.codeagent_tools import SqlToolPolicy, SqlValidationResult


class RecordingPostgresConnection:
    dialect = SimpleNamespace(name="postgresql")

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.readonly = False

    def exec_driver_sql(self, sql: str) -> None:
        self.commands.append(sql)
        if sql == "SET TRANSACTION READ ONLY":
            self.readonly = True

    def execute(self, statement):
        if str(statement).lstrip().upper().startswith("DELETE") and self.readonly:
            raise RuntimeError("cannot execute DELETE in a read-only transaction")
        raise AssertionError("The bypass test must reach the database read-only boundary.")


def _permissive_policy() -> SqlToolPolicy:
    return SqlToolPolicy(
        allowed_tables=["user_accounts"],
        blocked_tables=[],
        allowed_fields={"user_accounts": ["id"]},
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
        "auth_demo_username": "disabled-admin",
        "auth_demo_password": "disabled-password",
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


def test_postgres_readonly_boundary_sets_transaction_before_timeout() -> None:
    connection = RecordingPostgresConnection()

    _apply_readonly_transaction(
        connection,
        Settings(readonly_sql_timeout_seconds=7),
    )

    assert connection.commands == [
        "SET TRANSACTION READ ONLY",
        "SET LOCAL statement_timeout = 7000",
    ]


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
    monkeypatch,
) -> None:
    connection = RecordingPostgresConnection()

    class FakeEngine:
        @contextmanager
        def begin(self):
            yield connection

    monkeypatch.setattr(
        codeagent_tool_runtime,
        "validate_readonly_sql",
        lambda sql, max_rows, policy: SqlValidationResult(
            allowed=True,
            normalized_sql="DELETE FROM user_accounts",
            risk_level="low",
            reasons=[],
            enforced_controls=[],
            tables=["user_accounts"],
            selected_fields=["id"],
            effective_max_rows=1,
            policy_violations=[],
        ),
    )

    settings = Settings(
        readonly_database_url="postgresql+psycopg://readonly:pass@postgres/codeagent",
        readonly_sql_timeout_seconds=3,
    )
    runtime = RuntimeResources(
        settings=settings,
        engine=FakeEngine(),  # type: ignore[arg-type]
        session_factory=None,  # type: ignore[arg-type]
        redis_client=None,  # type: ignore[arg-type]
        model_gateway=None,  # type: ignore[arg-type]
        readonly_engine=FakeEngine(),  # type: ignore[arg-type]
    )
    with bind_runtime(runtime):
        result = execute_readonly_sql(
            "select id from user_accounts",
            max_rows=1,
            settings=settings,
            policy=_permissive_policy(),
        )

    assert result.status == "failed"
    assert "read-only transaction" in result.summary
    assert connection.commands == [
        "SET TRANSACTION READ ONLY",
        "SET LOCAL statement_timeout = 3000",
    ]
