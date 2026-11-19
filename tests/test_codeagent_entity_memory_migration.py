import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.db.base import Base
from app.db.models import CodeAgentUserEntityMemory


def test_entity_memory_migration_creates_the_orm_schema_and_preserves_existing_tables(postgres_test_engine):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/20261103_0012_user_entity_memories.py"
    spec = importlib.util.spec_from_file_location("entity_memory_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with postgres_test_engine.begin() as connection:
        Base.metadata.create_all(connection, tables=[table for name, table in Base.metadata.tables.items()
                                                     if name != "codeagent_user_entity_memories"])
        existing = set(inspect(connection).get_table_names())
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        actual = {c["name"]: c["type"] for c in inspect(connection).get_columns("codeagent_user_entity_memories")}
        assert set(actual) == set(CodeAgentUserEntityMemory.__table__.columns.keys())
        assert isinstance(actual["permission_tags"], postgresql.JSONB)
        assert {c["name"] for c in inspect(connection).get_unique_constraints("codeagent_user_entity_memories")} == {
            "uq_codeagent_entity_memory_scope_name"}
        migration.downgrade()
        assert set(inspect(connection).get_table_names()) == existing
    assert "JSONB" in str(CreateTable(CodeAgentUserEntityMemory.__table__).compile(dialect=postgresql.dialect()))
