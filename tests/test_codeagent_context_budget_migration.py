from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.core.config import Settings


ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = (
    ROOT / "alembic" / "versions" / "20260811_0009_context_trust_budgets.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("context_trust_budgets_0009", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _create_0008_schema(connection: sa.Connection) -> None:
    metadata = sa.MetaData()
    sa.Table(
        "codeagent_tasks",
        metadata,
        sa.Column("id", sa.String(36), primary_key=True),
    )
    sa.Table(
        "codeagent_tool_calls",
        metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "task_id",
            sa.String(36),
            sa.ForeignKey("codeagent_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(32), nullable=False),
    )
    metadata.create_all(connection)
    connection.execute(sa.text("INSERT INTO codeagent_tasks (id) VALUES ('task-1')"))
    connection.execute(
        sa.text(
            "INSERT INTO codeagent_tool_calls (id, task_id, status) "
            "VALUES ('ledger-1', 'task-1', 'succeeded')"
        )
    )


def test_0009_upgrade_and_downgrade_preserve_legacy_null_semantics() -> None:
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _create_0008_schema(connection)
        migration = _load_migration()
        migration.op = Operations(MigrationContext.configure(connection))

        migration.upgrade()

        inspector = sa.inspect(connection)
        result_trust = next(
            column
            for column in inspector.get_columns("codeagent_tool_calls")
            if column["name"] == "result_trust"
        )
        assert result_trust["nullable"] is True
        assert "codeagent_budget_records" in inspector.get_table_names()
        assert {
            index["name"] for index in inspector.get_indexes("codeagent_tool_calls")
        } >= {"ix_codeagent_tool_calls_task_status_result_trust"}
        assert {
            constraint["name"]
            for constraint in inspector.get_unique_constraints("codeagent_budget_records")
        } >= {"uq_codeagent_budget_records_task_bucket_window_call"}
        assert connection.scalar(
            sa.text(
                "SELECT result_trust FROM codeagent_tool_calls WHERE id = 'ledger-1'"
            )
        ) is None

        migration.downgrade()

        inspector = sa.inspect(connection)
        assert "codeagent_budget_records" not in inspector.get_table_names()
        assert "result_trust" not in {
            column["name"] for column in inspector.get_columns("codeagent_tool_calls")
        }


def test_context_trust_and_budget_feature_flags_default_off() -> None:
    settings = Settings(_env_file=None)

    assert settings.codeagent_context_trust_enabled is False
    assert settings.codeagent_budgets_enabled is False
    assert settings.trusted_data_policy_path == "config/trusted_data_policies.json"
    assert settings.budget_policy_path == "config/budget_policies.json"
