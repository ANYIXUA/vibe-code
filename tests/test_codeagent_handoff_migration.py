import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def migration(connection):
    path = Path(__file__).resolve().parents[1] / 'alembic/versions/20261014_0011_handoff_controls.py'
    assert path.exists(), 'control-plane migration is missing'
    spec = importlib.util.spec_from_file_location('handoff_0011', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = Operations(MigrationContext.configure(connection))
    return module


def test_handoff_migration_preserves_tasks_and_protects_accounting_history():
    engine = sa.create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        connection.execute(sa.text('CREATE TABLE codeagent_tasks (id VARCHAR(36) PRIMARY KEY, status VARCHAR(32))'))
        connection.execute(sa.text("INSERT INTO codeagent_tasks VALUES ('existing', 'running')"))
        module = migration(connection)
        module.upgrade()
        assert connection.scalar(sa.text('SELECT status FROM codeagent_tasks')) == 'running'
        assert connection.scalar(sa.text('SELECT lease_expires_at FROM codeagent_tasks')) is None
        assert {'codeagent_model_calls', 'codeagent_model_quota_buckets'} <= set(sa.inspect(connection).get_table_names())
        connection.execute(sa.text("UPDATE codeagent_tasks SET cancel_requested_at=CURRENT_TIMESTAMP"))
        with pytest.raises(RuntimeError, match='cancellation'):
            module.downgrade()
        connection.execute(sa.text('UPDATE codeagent_tasks SET cancel_requested_at=NULL'))
        connection.execute(sa.text("INSERT INTO codeagent_model_quota_buckets VALUES ('global:day:test',1,0)"))
        with pytest.raises(RuntimeError, match='accounting'):
            module.downgrade()
        connection.execute(sa.text('DELETE FROM codeagent_model_quota_buckets'))
        module.downgrade()
        assert connection.scalar(sa.text('SELECT status FROM codeagent_tasks')) == 'running'
        assert 'codeagent_model_calls' not in sa.inspect(connection).get_table_names()


def test_handoff_migration_preserves_other_modules_model_ledger():
    engine = sa.create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        connection.execute(sa.text('PRAGMA foreign_keys=ON'))
        connection.execute(sa.text('CREATE TABLE codeagent_tasks (id VARCHAR(36) PRIMARY KEY, status VARCHAR(32))'))
        connection.execute(sa.text('CREATE TABLE model_calls (id VARCHAR(36) PRIMARY KEY, legacy_payload TEXT)'))
        connection.execute(sa.text("INSERT INTO model_calls VALUES ('legacy-call', 'preserved')"))
        connection.execute(sa.text('CREATE TABLE usage_records (model_call_id VARCHAR(36) REFERENCES model_calls(id))'))
        connection.execute(sa.text("INSERT INTO usage_records VALUES ('legacy-call')"))
        connection.execute(sa.text('CREATE TABLE model_quota_buckets (legacy_key TEXT PRIMARY KEY)'))
        connection.execute(sa.text("INSERT INTO model_quota_buckets VALUES ('preserved-quota')"))
        module = migration(connection)
        module.upgrade()
        assert {'codeagent_model_calls', 'codeagent_model_quota_buckets'} <= set(sa.inspect(connection).get_table_names())
        module.downgrade()
        assert connection.scalar(sa.text('SELECT legacy_payload FROM model_calls')) == 'preserved'
        assert connection.scalar(sa.text('SELECT model_call_id FROM usage_records')) == 'legacy-call'
        assert connection.scalar(sa.text('SELECT legacy_key FROM model_quota_buckets')) == 'preserved-quota'
