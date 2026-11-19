"""服务入口不得在 Alembic 迁移之前创建 PostgreSQL 表。"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_mock_engine

from app.cli import create_user
from app.workers import codeagent_worker


def runtime_for(settings, engine):
    return SimpleNamespace(settings=settings, engine=engine,
        session_factory=lambda: SimpleNamespace(close=lambda: None), close=lambda: None)


def run_worker_once(monkeypatch, runtime):
    monkeypatch.setattr(codeagent_worker, 'parse_args', lambda: SimpleNamespace(once=True))
    monkeypatch.setattr(codeagent_worker, 'ensure_codeagent_consumer_group', lambda **kwargs: None)
    monkeypatch.setattr(codeagent_worker, '_run_recovery_cycle', lambda: None)
    monkeypatch.setattr(codeagent_worker, '_consume_single_batch', lambda consumer: None)
    codeagent_worker.worker_main(resources=runtime)


@pytest.mark.parametrize("app_env", ["development", "test"])
def test_postgres_worker_startup_emits_no_schema_ddl(monkeypatch, bound_test_runtime, app_env):
    statements = []
    engine = create_mock_engine('postgresql+psycopg://', lambda sql, *a, **k: statements.append(sql))
    settings = bound_test_runtime.settings.model_copy(update={
        'app_env': app_env,
        'database_url_override': 'postgresql+psycopg://startup:startup-test-password@unused/startup'})
    run_worker_once(monkeypatch, runtime_for(settings, engine))
    assert not statements, 'Worker created tables before the API migration could run'


def test_postgres_user_cli_does_not_create_future_tables(monkeypatch, bound_test_runtime):
    statements = []
    engine = create_mock_engine('postgresql+psycopg://', lambda sql, *a, **k: statements.append(sql))
    settings = bound_test_runtime.settings.model_copy(update={
        'database_url_override': 'postgresql+psycopg://startup:startup-test-password@unused/startup'})
    runtime = runtime_for(settings, engine)
    monkeypatch.setattr(create_user, 'parse_args', lambda: SimpleNamespace(
        username='startup-user', password='startup-test-password', role='user', update_existing=False))
    monkeypatch.setattr(create_user, 'load_settings', lambda: settings)
    monkeypatch.setattr(create_user, 'create_runtime_resources', lambda settings: runtime)
    monkeypatch.setattr(create_user, 'upsert_user_account', lambda **kwargs:
        SimpleNamespace(username='startup-user', role='user', is_active=True))
    create_user.main()
    assert not statements, 'User creation created tables outside Alembic'
