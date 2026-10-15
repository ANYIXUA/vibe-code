from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def migration(connection):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/20261013_0010_durable_agent_execution.py"
    spec = importlib.util.spec_from_file_location("durable_agent_0010", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = Operations(MigrationContext.configure(connection))
    return module


def old_schema(connection):
    metadata = sa.MetaData()
    sa.Table("codeagent_tasks", metadata, sa.Column("id", sa.String(36), primary_key=True))
    sa.Table("codeagent_tool_calls", metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("task_id", sa.String(36), sa.ForeignKey("codeagent_tasks.id")),
        sa.Column("status", sa.String(32), nullable=False),
        sa.CheckConstraint("status IN ('received','denied','waiting_confirmation','approved','executing','succeeded','failed','canceled')", name="ck_codeagent_tool_calls_status"))
    metadata.create_all(connection)
    connection.execute(sa.text("INSERT INTO codeagent_tasks (id) VALUES ('task-1')"))
    connection.execute(sa.text("INSERT INTO codeagent_tool_calls (id,task_id,status) VALUES ('call-1','task-1','succeeded')"))


def test_durable_migration_preserves_existing_calls_and_round_trips():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        old_schema(connection)
        upgrade = migration(connection)
        upgrade.upgrade()
        assert "codeagent_side_effect_receipts" in sa.inspect(connection).get_table_names()
        assert connection.scalar(sa.text("SELECT status FROM codeagent_tool_calls WHERE id='call-1'")) == "succeeded"
        assert connection.scalar(sa.text("SELECT side_effect_key FROM codeagent_tool_calls WHERE id='call-1'")) is None
        upgrade.downgrade()
        assert "codeagent_side_effect_receipts" not in sa.inspect(connection).get_table_names()
        assert "side_effect_key" not in {c["name"] for c in sa.inspect(connection).get_columns("codeagent_tool_calls")}
        assert connection.scalar(sa.text("SELECT status FROM codeagent_tool_calls WHERE id='call-1'")) == "succeeded"


def test_downgrade_refuses_unknown_outcomes_without_dropping_receipts():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        old_schema(connection)
        upgrade = migration(connection)
        upgrade.upgrade()
        connection.execute(sa.text("UPDATE codeagent_tool_calls SET status='outcome_unknown' WHERE id='call-1'"))
        with pytest.raises(RuntimeError, match="Reconcile"):
            upgrade.downgrade()
        assert "codeagent_side_effect_receipts" in sa.inspect(connection).get_table_names()
        assert connection.scalar(sa.text("SELECT status FROM codeagent_tool_calls WHERE id='call-1'")) == "outcome_unknown"


def test_downgrade_refuses_pending_dispatch_without_dropping_tables():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        old_schema(connection)
        upgrade = migration(connection)
        upgrade.upgrade()
        connection.execute(sa.text("INSERT INTO codeagent_task_dispatch_outbox "
            "(id,tenant_id,task_id,task_state_version,reason,status,attempt_count) "
            "VALUES ('dispatch-1','tenant-a','task-1',1,'request','pending',0)"))
        with pytest.raises(RuntimeError, match="dispatch"):
            upgrade.downgrade()
        assert "codeagent_side_effect_receipts" in sa.inspect(connection).get_table_names()
        assert connection.scalar(sa.text("SELECT status FROM codeagent_task_dispatch_outbox")) == "pending"
