from sqlalchemy import event, text

from app.core.config import Settings
from app.core.runtime import RuntimeResources, bind_runtime, create_runtime_resources
from app.services.codeagent_tool_runtime import execute_readonly_sql
from app.services.codeagent_tools import SqlToolPolicy


def test_readonly_sql_execution_requires_readonly_database_url(make_test_runtime) -> None:
    with bind_runtime(make_test_runtime()):
        result = execute_readonly_sql(
            "select id from user_accounts",
            settings=Settings(readonly_database_url=""),
        )

    assert result.status == "blocked"
    assert "READONLY_DATABASE_URL" in result.summary


def test_readonly_sql_execution_uses_readonly_dsn_max_rows_and_masking(
    postgres_test_engine,
    postgres_test_url,
) -> None:
    with postgres_test_engine.begin() as connection:
        schema = connection.scalar(text("SELECT current_schema()"))
        connection.execute(text("create table customers (id integer, email text, username text)"))
        connection.execute(
            text(
                "insert into customers (id, email, username) values "
                "(1, 'alpha@example.com', 'alpha'), "
                "(2, 'beta@example.com', 'beta'), "
                "(3, 'gamma@example.com', 'gamma')"
            )
        )

    table = f"{schema}.customers"
    policy = SqlToolPolicy(
        allowed_tables=[table],
        blocked_tables=[],
        allowed_fields={table: ["id", "email", "username"]},
        blocked_fields={},
        masked_fields={table: ["email"]},
        allow_select_star_tables=[],
    )
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url_override=postgres_test_url,
        readonly_database_url=postgres_test_url,
        readonly_sql_max_rows=2,
    )

    runtime = create_runtime_resources(settings)

    @event.listens_for(runtime.engine, "engine_connect")
    def reject_primary_connection(_connection) -> None:
        raise AssertionError("Readonly SQL execution must use the separate readonly engine.")

    try:
        with bind_runtime(runtime):
            result = execute_readonly_sql(
                "select c.id, lower(c.address) as contact, c.username, 'a  :status' as label "
                f"from (select id, email as address, username from {table}) c order by c.id limit 99",
                max_rows=10,
                settings=settings,
                policy=policy,
            )
    finally:
        runtime.close()

    assert result.status == "success"
    assert result.data["row_count"] == 2
    assert result.data["rows"][0]["contact"] == "al***om"
    assert result.data["rows"][0]["label"] == "a  :status"
    assert result.data["sensitive_columns_masked"] == ["contact"]
    assert result.data["validation"]["effective_max_rows"] == 2
    assert result.data["validation"]["normalized_sql"].endswith("LIMIT 2")


def test_readonly_sql_execution_blocks_settings_that_do_not_match_bound_engine() -> None:
    class UnexpectedEngine:
        def begin(self):
            raise AssertionError("mismatched settings must not execute against the bound engine")

        def dispose(self) -> None:
            pass

    class CleanupOnly:
        def close(self) -> None:
            pass

    bound_settings = Settings(readonly_database_url="postgresql+psycopg://readonly@postgres/readonly")
    runtime = RuntimeResources(
        settings=bound_settings,
        engine=UnexpectedEngine(),  # type: ignore[arg-type]
        session_factory=None,  # type: ignore[arg-type]
        redis_client=CleanupOnly(),  # type: ignore[arg-type]
        model_gateway=None,  # type: ignore[arg-type]
        readonly_engine=UnexpectedEngine(),  # type: ignore[arg-type]
    )
    try:
        with bind_runtime(runtime):
            result = execute_readonly_sql(
                "select id from user_accounts",
                settings=Settings(readonly_database_url="postgresql+psycopg://readonly@postgres/different"),
            )
    finally:
        runtime.close()

    assert result.status == "blocked"
    assert "do not match" in result.summary
