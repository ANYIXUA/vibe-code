from sqlalchemy import create_engine, text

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


def test_readonly_sql_execution_uses_readonly_dsn_max_rows_and_masking(tmp_path) -> None:
    db_path = tmp_path / "readonly.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as connection:
        connection.execute(text("create table customers (id integer, email text, username text)"))
        connection.execute(
            text(
                "insert into customers (id, email, username) values "
                "(1, 'alpha@example.com', 'alpha'), "
                "(2, 'beta@example.com', 'beta'), "
                "(3, 'gamma@example.com', 'gamma')"
            )
        )

    policy = SqlToolPolicy(
        allowed_tables=["customers"],
        blocked_tables=[],
        allowed_fields={"customers": ["id", "email", "username"]},
        blocked_fields={},
        masked_fields={"customers": ["email"]},
        allow_select_star_tables=[],
    )
    settings = Settings(readonly_database_url=f"sqlite:///{db_path}", readonly_sql_max_rows=2)

    runtime = create_runtime_resources(settings)
    try:
        with bind_runtime(runtime):
            result = execute_readonly_sql(
                "select id, email, username from customers limit 99",
                max_rows=10,
                settings=settings,
                policy=policy,
            )
    finally:
        runtime.close()

    assert result.status == "success"
    assert result.data["row_count"] == 2
    assert result.data["rows"][0]["email"] == "al***om"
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

    bound_settings = Settings(readonly_database_url="sqlite:///:memory:")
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
                settings=Settings(readonly_database_url="sqlite:///different.db"),
            )
    finally:
        runtime.close()

    assert result.status == "blocked"
    assert "do not match" in result.summary
