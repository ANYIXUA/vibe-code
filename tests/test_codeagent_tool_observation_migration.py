import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_outcome_migration_preserves_legacy_rows_and_round_trips():
    path = Path(__file__).resolve().parents[1] / 'alembic/versions/20261103_0013_tool_observation_outcomes.py'
    spec = importlib.util.spec_from_file_location('tool_outcomes_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        connection.execute(sa.text('CREATE TABLE codeagent_tool_calls (id TEXT PRIMARY KEY, status TEXT, result_summary JSON)'))
        connection.execute(sa.text("INSERT INTO codeagent_tool_calls VALUES ('legacy', 'failed', :result)"),
                           {'result': '{"status":"blocked"}'})
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        row = connection.execute(sa.text('SELECT * FROM codeagent_tool_calls')).mappings().one()
        assert row['status'] == 'failed' and row['result_summary'] == '{"status":"blocked"}'
        assert row['observation_status'] is None and row['observation_error_code'] is None
        connection.execute(sa.text("UPDATE codeagent_tool_calls SET observation_status='failed', observation_error_code='MCP_EXECUTION_FAILED'"))
        migration.downgrade()
        assert {column['name'] for column in sa.inspect(connection).get_columns('codeagent_tool_calls')} == {'id', 'status', 'result_summary'}
        assert connection.scalar(sa.text('SELECT status FROM codeagent_tool_calls')) == 'failed'
