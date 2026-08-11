from __future__ import annotations

from pathlib import Path
from queue import Queue
from threading import Barrier, BrokenBarrierError, Thread

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.runtime import RuntimeResources, bind_runtime
from app.db.models import CodeAgentTask, CodeAgentToolCall
from app.db.session import init_db
from app.services.persistence import update_codeagent_task_running


class _NoopRedis:
    def close(self) -> None:
        pass


def _make_file_runtime(database_path: Path) -> RuntimeResources:
    database_url = f"sqlite:///{database_path.as_posix()}"
    engine = create_engine(database_url)
    return RuntimeResources(
        settings=Settings(_env_file=None, app_env="test", database_url_override=database_url),
        engine=engine,
        session_factory=sessionmaker(bind=engine, autoflush=False, autocommit=False),
        redis_client=_NoopRedis(),  # type: ignore[arg-type]
        model_gateway=None,  # type: ignore[arg-type]
        readonly_engine=None,
    )


def _create_pre_0008_tables(engine, *, nullable_state_version: bool = False) -> None:
    state_version_column = ",\n            state_version INTEGER" if nullable_state_version else ""
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE chat_sessions (
                    id VARCHAR(36) PRIMARY KEY,
                    owner_username VARCHAR(100) NOT NULL,
                    tenant_id VARCHAR(100) NOT NULL,
                    title VARCHAR(200),
                    status VARCHAR(32) NOT NULL,
                    is_deleted BOOLEAN NOT NULL,
                    deleted_at DATETIME,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
        )
        connection.execute(
            text(
                f"""
                CREATE TABLE codeagent_tasks (
                    id VARCHAR(36) PRIMARY KEY,
                    parent_task_id VARCHAR(36),
                    sandbox_binding_id VARCHAR(36) NOT NULL,
                    session_id VARCHAR(36) NOT NULL,
                    requested_by VARCHAR(100) NOT NULL,
                    tenant_id VARCHAR(100) NOT NULL,
                    permission_tags JSON NOT NULL,
                    topic VARCHAR(4000) NOT NULL,
                    runtime_version VARCHAR(80) NOT NULL,
                    status VARCHAR(32) NOT NULL,
                    retry_count INTEGER NOT NULL,
                    last_error TEXT,
                    next_retry_at DATETIME,
                    is_deleted BOOLEAN NOT NULL,
                    deleted_at DATETIME,
                    plan JSON NOT NULL,
                    findings JSON NOT NULL,
                    final_report TEXT NOT NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL{state_version_column}
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE codeagent_tool_calls (
                    id VARCHAR(36) PRIMARY KEY,
                    tenant_id VARCHAR(100) NOT NULL,
                    task_id VARCHAR(36) NOT NULL,
                    session_id VARCHAR(36) NOT NULL,
                    tool_call_id VARCHAR(120) NOT NULL,
                    requested_by VARCHAR(100) NOT NULL,
                    agent_name VARCHAR(80) NOT NULL,
                    tool_name VARCHAR(100) NOT NULL,
                    permission_tags JSON NOT NULL,
                    status VARCHAR(32) NOT NULL,
                    arguments_hash VARCHAR(128) NOT NULL,
                    normalized_arguments JSON NOT NULL,
                    policy_version VARCHAR(80) NOT NULL,
                    permission_action VARCHAR(16) NOT NULL,
                    confirmation_token_hash VARCHAR(128),
                    confirmation_expires_at DATETIME,
                    result_summary JSON NOT NULL,
                    error_message TEXT,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO chat_sessions (
                    id, owner_username, tenant_id, title, status, is_deleted, created_at, updated_at
                ) VALUES (
                    'session-1', 'alice', 'tenant-a', 'legacy session', 'active', 0,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO codeagent_tasks (
                    id, sandbox_binding_id, session_id, requested_by, tenant_id, permission_tags,
                    topic, runtime_version, status, retry_count, is_deleted, plan, findings,
                    final_report, created_at, updated_at
                ) VALUES (
                    'task-1', 'task-1', 'session-1', 'alice', 'tenant-a', '["public"]',
                    'legacy SQLite task', 'dynamic-agent-v1', 'queued', 0, 0, '[]', '[]', '',
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO codeagent_tool_calls (
                    id, tenant_id, task_id, session_id, tool_call_id, requested_by, agent_name,
                    tool_name, permission_tags, status, arguments_hash, normalized_arguments,
                    policy_version, permission_action, result_summary, created_at, updated_at
                ) VALUES (
                    'tool-call-1', 'tenant-a', 'task-1', 'session-1', 'call-1', 'alice', 'general',
                    'log_query', '["public"]', 'received', 'legacy-hash', '{}', 'policy-v1', 'allow',
                    '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                """
            )
        )


def test_init_db_upgrades_legacy_file_sqlite_for_orm_reads_writes_and_task_cas(tmp_path: Path) -> None:
    runtime = _make_file_runtime(tmp_path / "legacy.sqlite3")
    _create_pre_0008_tables(runtime.engine)
    try:
        with bind_runtime(runtime):
            init_db()
            before_second_init = {
                table_name: tuple(
                    column["name"]
                    for column in inspect(runtime.engine).get_columns(table_name)
                )
                for table_name in ("codeagent_tasks", "codeagent_tool_calls")
            }

            db = runtime.session_factory()
            try:
                task = db.get(CodeAgentTask, "task-1")
                tool_call = db.get(CodeAgentToolCall, "tool-call-1")

                assert task is not None
                assert task.agent_name == "general"
                assert task.state_version == 0
                assert task.execution_claim_id is None
                assert tool_call is not None
                assert tool_call.execution_claim_id is None

                claimed_task = update_codeagent_task_running(db, task, claim_id="legacy-task-claim")
                tool_call.execution_claim_id = "legacy-tool-call-claim"
                db.commit()
                db.refresh(tool_call)

                assert claimed_task.status == "running"
                assert claimed_task.state_version == 1
                assert claimed_task.execution_claim_id == "legacy-task-claim"
                assert tool_call.execution_claim_id == "legacy-tool-call-claim"
            finally:
                db.close()

            init_db()
            after_second_init = {
                table_name: tuple(
                    column["name"]
                    for column in inspect(runtime.engine).get_columns(table_name)
                )
                for table_name in ("codeagent_tasks", "codeagent_tool_calls")
            }
    finally:
        runtime.close()

    assert before_second_init == after_second_init
    assert {"agent_name", "state_version", "execution_claim_id"}.issubset(
        before_second_init["codeagent_tasks"]
    )
    assert "execution_claim_id" in before_second_init["codeagent_tool_calls"]


def test_init_db_backfills_null_state_versions_in_legacy_file_sqlite(tmp_path: Path) -> None:
    runtime = _make_file_runtime(tmp_path / "partial-legacy.sqlite3")
    _create_pre_0008_tables(runtime.engine, nullable_state_version=True)
    try:
        with bind_runtime(runtime):
            init_db()
            db = runtime.session_factory()
            try:
                task = db.get(CodeAgentTask, "task-1")
                assert task is not None
                assert task.state_version == 0
            finally:
                db.close()
    finally:
        runtime.close()


def test_init_db_serializes_concurrent_legacy_sqlite_upgrades(tmp_path: Path) -> None:
    database_path = tmp_path / "concurrent-legacy.sqlite3"
    runtimes = (_make_file_runtime(database_path), _make_file_runtime(database_path))
    _create_pre_0008_tables(runtimes[0].engine)
    start_barrier = Barrier(3)
    alter_barrier = Barrier(2)
    errors: Queue[BaseException] = Queue()

    def synchronize_first_legacy_alter(
        _connection,
        _cursor,
        statement: str,
        _parameters,
        _context,
        _executemany: bool,
    ) -> None:
        normalized_statement = " ".join(statement.upper().split())
        if not normalized_statement.startswith(
            "ALTER TABLE CODEAGENT_TASKS ADD COLUMN AGENT_NAME"
        ):
            return
        try:
            alter_barrier.wait(timeout=2)
        except BrokenBarrierError:
            # With correct serialization, only the lock holder reaches ALTER;
            # the second initializer re-inspects the upgraded schema afterward.
            pass

    for runtime in runtimes:
        event.listen(runtime.engine, "before_cursor_execute", synchronize_first_legacy_alter)

    def initialize(runtime: RuntimeResources) -> None:
        try:
            start_barrier.wait(timeout=5)
            with bind_runtime(runtime):
                init_db()
        except BaseException as exc:
            errors.put(exc)

    threads = tuple(Thread(target=initialize, args=(runtime,)) for runtime in runtimes)
    try:
        for thread in threads:
            thread.start()
        start_barrier.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=10)

        assert all(not thread.is_alive() for thread in threads)
        assert errors.empty(), tuple(errors.queue)
        task_columns = {
            column["name"] for column in inspect(runtimes[0].engine).get_columns("codeagent_tasks")
        }
        tool_call_columns = {
            column["name"]
            for column in inspect(runtimes[0].engine).get_columns("codeagent_tool_calls")
        }
        assert {"agent_name", "state_version", "execution_claim_id"}.issubset(task_columns)
        assert "execution_claim_id" in tool_call_columns
    finally:
        for thread in threads:
            thread.join(timeout=10)
        for runtime in runtimes:
            event.remove(runtime.engine, "before_cursor_execute", synchronize_first_legacy_alter)
            runtime.close()
