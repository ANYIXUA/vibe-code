"""Opt-in PostgreSQL/Redis acceptance; deliberately excluded from default collection.

Set VIBE_TEST_POSTGRES_URL and VIBE_TEST_REDIS_URL to disposable loopback services,
then explicitly run: python -m pytest tests/integration_durable_services.py -q
The PostgreSQL database name must start with durable_test_. Each test owns a random
schema and Redis stream; existing application configuration is never used.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import threading
from urllib.parse import urlsplit
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
from redis import Redis
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.runtime import bind_runtime
from app.db.base import Base
from app.db.models import (
    ChatSession, CodeAgentTask, CodeAgentSideEffectReceipt, CodeAgentTaskDispatchOutbox,
    CodeAgentToolCall,
)
from app.services.codeagent_dispatch_outbox import flush_task_dispatch_outbox
from app.services.codeagent_side_effects import SideEffectAdapter, reconcile_side_effects
from app.services.codeagent_tool_call_store import transition_tool_call
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.task_queue import (
    acknowledge_codeagent_task_message, enqueue_codeagent_task, read_codeagent_task_message,
)
import test_codeagent_durable_execution as checkpoint_tests
import test_codeagent_side_effects as effect_tests
import test_codeagent_reconciliation_safety as reconciliation_tests
import test_codeagent_execution_atomicity as atomicity_tests
import test_codeagent_dispatch_outbox as dispatch_tests
import test_model_boundary_accounting as model_boundary_tests
import test_codeagent_task_controls as control_tests
from test_codeagent_durable_execution import durable_task
from test_codeagent_side_effects import effect_db, effect_request
from test_codeagent_dispatch_outbox import queued_intent


def test_retention_preserves_pending_and_undelivered_redis_entries(bound_test_runtime):
    import importlib.util
    spec = importlib.util.find_spec('app.services.codeagent_retention')
    assert spec is not None, 'safe stream retention is missing'
    from app.services.codeagent_retention import prune_acknowledged_stream
    client = bound_test_runtime.redis_client
    stream = bound_test_runtime.settings.redis_codeagent_stream
    for number in range(1, 5):
        client.xadd(stream, {'task_id': str(number)}, id=f'{number}-0')
    client.xgroup_create(stream, 'retention-test', id='0-0')
    client.xreadgroup('retention-test', 'reader', {stream: '>'}, count=3)
    client.xack(stream, 'retention-test', '1-0', '3-0')
    cutoff = datetime.now(timezone.utc)
    assert prune_acknowledged_stream(client, stream, before=cutoff, apply=False) == 1
    assert client.xlen(stream) == 4
    assert prune_acknowledged_stream(client, stream, before=cutoff, apply=True) == 1
    assert [row[0] for row in client.xrange(stream)] == ['2-0', '3-0', '4-0']
    client.xack(stream, 'retention-test', '2-0')
    assert prune_acknowledged_stream(client, stream, before=cutoff, apply=True) == 1
    assert [row[0] for row in client.xrange(stream)] == ['3-0', '4-0']


def test_stream_retention_without_consumer_group_preserves_everything(bound_test_runtime):
    import importlib.util
    spec = importlib.util.find_spec('app.services.codeagent_retention')
    assert spec is not None
    from app.services.codeagent_retention import prune_acknowledged_stream
    client = bound_test_runtime.redis_client
    stream = bound_test_runtime.settings.redis_codeagent_stream
    client.xadd(stream, {'task_id': 'undelivered'}, id='1-0')
    assert prune_acknowledged_stream(client, stream, before=datetime.now(timezone.utc), apply=True) == 0
    assert client.xlen(stream) == 1


# Reuse assertions against a real database rather than duplicating the SQLite suite.
# This one test creates its own SQLite engine and must not count as PG coverage.
_EXCLUDED = {"test_confirmation_dispatch_failure_preserves_approval_token_and_waiting_state"}
for _module in (checkpoint_tests, effect_tests, reconciliation_tests, atomicity_tests, dispatch_tests):
    for _name, _value in vars(_module).items():
        if _name.startswith("test_") and callable(_value) and _name not in _EXCLUDED:
            globals()[_name] = _value

for _name, _value in vars(model_boundary_tests).items():
    if _name.startswith('test_') and callable(_value):
        globals()[_name] = _value
for _name in ('test_stale_recovery_respects_retry_budget', 'test_worker_stale_message_at_budget_does_not_start_execution',
              'test_cancel_during_model_prevents_following_tool', 'test_cancel_during_tool_retains_provider_fact_and_stops_next_model',
              'test_expired_worker_cannot_call_model_or_save_progress', 'test_worker_cancel_during_model_has_complete_event_history',
              'test_worker_failure_after_lease_expiry_leaves_outcome_to_recovery',
              'test_worker_does_not_persist_late_progress_after_lease_expiry'):
    globals()[_name] = getattr(control_tests, _name)


@pytest.fixture
def model_db(bound_test_runtime):
    Base.metadata.create_all(bound_test_runtime.engine)
    yield bound_test_runtime.session_factory


def _service_urls():
    pg_value = os.getenv("VIBE_TEST_POSTGRES_URL", "")
    redis_value = os.getenv("VIBE_TEST_REDIS_URL", "")
    if not pg_value or not redis_value:
        pytest.skip("Set both VIBE_TEST_POSTGRES_URL and VIBE_TEST_REDIS_URL for isolated acceptance")
    pg = make_url(pg_value)
    redis_url = urlsplit(redis_value)
    loopback = {"localhost", "127.0.0.1", "::1"}
    if (pg.get_backend_name() != "postgresql" or pg.host not in loopback
            or not (pg.database or "").startswith("durable_test_") or pg.query):
        pytest.fail("PostgreSQL acceptance requires a loopback durable_test_ database without URL options")
    if redis_url.scheme != "redis" or redis_url.hostname not in loopback or redis_url.query:
        pytest.fail("Redis acceptance requires a loopback redis:// URL without options")
    return pg.set(drivername="postgresql+psycopg"), redis_value


@pytest.fixture
def bound_test_runtime(make_test_runtime):
    pg_url, redis_url = _service_urls()
    original = make_test_runtime()
    namespace = "durable_test_" + uuid4().hex
    options = "-cstatement_timeout=20000 -clock_timeout=8000"
    admin = sa.create_engine(pg_url, connect_args={"connect_timeout": 5, "options": options})
    scoped_url = pg_url.update_query_dict({
        "connect_timeout": "5", "options": f"{options} -csearch_path={namespace}",
    })
    engine = sa.create_engine(scoped_url, pool_pre_ping=True)
    client = Redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=3, socket_timeout=3)
    runtime = replace(original, engine=engine,
        session_factory=sessionmaker(bind=engine, autoflush=False, autocommit=False),
        redis_client=client, settings=original.settings.model_copy(update={
            "database_url_override": scoped_url.render_as_string(hide_password=False),
            "redis_codeagent_stream": namespace + ":stream",
            "redis_codeagent_group": namespace + ":workers",
            "redis_stream_block_milliseconds": 20,
        }))
    created = False
    try:
        assert client.ping()
        with admin.begin() as connection:
            connection.execute(sa.schema.CreateSchema(namespace))
        created = True
        with bind_runtime(runtime):
            try:
                yield runtime
            finally:
                try:
                    client.delete(runtime.settings.redis_codeagent_stream)
                finally:
                    runtime.close()
    finally:
        engine.dispose()
        client.close()
        try:
            if created:
                with admin.begin() as connection:
                    connection.execute(sa.schema.DropSchema(namespace, cascade=True))
        finally:
            admin.dispose()


def test_postgres_full_history_and_durable_migration_preserve_old_records(bound_test_runtime, monkeypatch):
    runtime = bound_test_runtime
    from app.core import config as application_config
    monkeypatch.setattr(application_config, "load_database_settings", lambda: runtime.settings)
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    command.upgrade(config, "20260811_0009")
    # Seed using the historical schema: current ORM includes future columns.
    task_id, session_id = str(uuid4()), str(uuid4())
    with runtime.engine.begin() as connection:
        sessions = sa.Table('chat_sessions', sa.MetaData(), autoload_with=connection)
        tasks = sa.Table('codeagent_tasks', sa.MetaData(), autoload_with=connection)
        connection.execute(sessions.insert().values(id=session_id, owner_username='alice', tenant_id='tenant-a',
            title='Existing session', status='active', is_deleted=False))
        connection.execute(tasks.insert().values(id=task_id, session_id=session_id, requested_by='alice',
            tenant_id='tenant-a', permission_tags=['public'], topic='Existing task', agent_name='general',
            runtime_version='dynamic-agent-v1', sandbox_binding_id=task_id, status='queued', retry_count=0,
            is_deleted=False, plan=[], findings=[], final_report=''))
    call_id = str(uuid4())
    with runtime.engine.begin() as connection:
        calls = sa.Table("codeagent_tool_calls", sa.MetaData(), autoload_with=connection)
        connection.execute(calls.insert().values(id=call_id, task_id=task_id, session_id=session_id,
            tenant_id="tenant-a", tool_call_id="old-call", requested_by="alice", agent_name="general",
            tool_name="search_code", permission_tags=["public"], status="succeeded",
            arguments_hash="a" * 64, normalized_arguments={"query": "Index"}, policy_version="old-policy",
            permission_action="allow", result_summary={"summary": "Existing result"}))
    # Another module can share this database and own generic ledger names.
    # Preserve its rows and incoming foreign keys throughout our migrations.
    with runtime.engine.begin() as connection:
        connection.execute(sa.text('CREATE TABLE model_calls (id UUID PRIMARY KEY, legacy_payload TEXT)'))
        connection.execute(sa.text("INSERT INTO model_calls VALUES (:id, 'preserved')"), {'id': str(uuid4())})
        connection.execute(sa.text('CREATE TABLE usage_records (model_call_id UUID REFERENCES model_calls(id))'))
        connection.execute(sa.text('INSERT INTO usage_records SELECT id FROM model_calls'))
        connection.execute(sa.text('CREATE TABLE model_quota_buckets (legacy_key TEXT PRIMARY KEY)'))
        connection.execute(sa.text("INSERT INTO model_quota_buckets VALUES ('legacy-quota')"))
    command.upgrade(config, "head")
    with runtime.engine.begin() as connection:
        assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == "20261014_0011"
        assert connection.scalar(sa.text('SELECT legacy_payload FROM model_calls')) == 'preserved'
        assert connection.scalar(sa.text('SELECT count(*) FROM usage_records')) == 1
        assert connection.scalar(sa.text('SELECT legacy_key FROM model_quota_buckets')) == 'legacy-quota'
        assert connection.scalar(sa.text("SELECT result_summary->>'summary' FROM codeagent_tool_calls")) == "Existing result"
        assert connection.scalar(sa.text("SELECT side_effect_key FROM codeagent_tool_calls")) is None
        connection.execute(sa.text("UPDATE codeagent_tool_calls SET status='outcome_unknown'"))
    with pytest.raises(RuntimeError, match="Reconcile"):
        command.downgrade(config, "20260811_0009")
    with runtime.engine.begin() as connection:
        assert "codeagent_side_effect_receipts" in sa.inspect(connection).get_table_names()
        connection.execute(sa.text("UPDATE codeagent_tool_calls SET status='succeeded'"))
        connection.execute(sa.text("INSERT INTO codeagent_task_dispatch_outbox "
            "(id,tenant_id,task_id,task_state_version,reason,status,attempt_count) "
            "VALUES (:id,'tenant-a',:task_id,1,'test','pending',0)"),
            {"id": str(uuid4()), "task_id": task_id})
    with pytest.raises(RuntimeError, match="dispatch"):
        command.downgrade(config, "20260811_0009")
    with runtime.engine.begin() as connection:
        connection.execute(sa.text("DELETE FROM codeagent_task_dispatch_outbox"))
    command.downgrade(config, "20260811_0009")
    with runtime.engine.connect() as connection:
        assert "codeagent_side_effect_receipts" not in sa.inspect(connection).get_table_names()
        assert "side_effect_key" not in {c["name"] for c in sa.inspect(connection).get_columns("codeagent_tool_calls")}
        assert connection.scalar(sa.text("SELECT status FROM codeagent_tool_calls WHERE id=:id"), {"id": call_id}) == "succeeded"
    command.upgrade(config, "head")


def test_postgres_competing_business_keys_send_once(effect_db, bound_test_runtime):
    runtime, db = bound_test_runtime, effect_db
    requests = [effect_request(db), effect_request(db)]
    adapter = SideEffectAdapter(key_builder=lambda request, task: "change:concurrent:v1")
    adapters = {"apply_patch": adapter}
    for request in requests:
        assert ToolPolicyGateway(db=db, mcp_call=lambda *args: pytest.fail("Unapproved send"),
            side_effect_adapters=adapters).execute(request).status == "waiting_confirmation"
        transition_tool_call(db, tenant_id=request.context.tenant_id, task_id=request.context.task_id,
            tool_call_id=request.tool_call_id, expected_status="waiting_confirmation", next_status="approved")
    db.rollback()
    barrier, started, release = threading.Barrier(2), threading.Event(), threading.Event()
    local, sends = threading.local(), []

    def synchronize_absent_receipt(connection, cursor, statement, parameters, context, executemany):
        if (statement.lstrip().startswith("SELECT") and "FROM codeagent_side_effect_receipts" in statement
                and "FOR UPDATE" in statement and not getattr(local, "synchronized", False)):
            local.synchronized = True
            barrier.wait(timeout=5)

    def sender(name, arguments):
        sends.append(name)
        started.set()
        assert release.wait(timeout=10)
        return MCPToolResult(name, arguments, "success", {"summary": "One committed effect"})

    def execute(request):
        with runtime.session_factory() as thread_db, bind_runtime(runtime):
            return ToolPolicyGateway(db=thread_db, mcp_call=sender,
                                     side_effect_adapters=adapters).execute(request)

    sa.event.listen(runtime.engine, "after_cursor_execute", synchronize_absent_receipt)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(execute, request) for request in requests}
            try:
                assert started.wait(timeout=8)
                completed, pending = wait(futures, timeout=8, return_when=FIRST_COMPLETED)
                assert len(completed) == len(pending) == 1
                assert next(iter(completed)).result().status == "manual_review"
            finally:
                release.set()
            assert sorted(f.result(timeout=8).status for f in futures) == ["manual_review", "succeeded"]
    finally:
        sa.event.remove(runtime.engine, "after_cursor_execute", synchronize_absent_receipt)
    assert sends == ["apply_patch"]
    assert db.query(CodeAgentSideEffectReceipt).count() == 1
    assert reconcile_side_effects(db, adapters=adapters)["repaired"] == 1
    assert {call.status for call in db.query(CodeAgentToolCall)} == {"succeeded"}
    assert sends == ["apply_patch"]


def test_real_redis_lost_database_ack_republishes_and_consumers_ack(durable_task, bound_test_runtime):
    db, task, request = durable_task
    runtime = bound_test_runtime
    task_id = task.id
    record_id = queued_intent(db, task)
    now = datetime.now(timezone.utc)

    def accepted_before_crash(task_id, **kwargs):
        enqueue_codeagent_task(task_id, **kwargs)
        raise SystemExit("Redis accepted; process terminated before database acknowledgement")

    with pytest.raises(SystemExit):
        flush_task_dispatch_outbox(db, publisher=accepted_before_crash, now=now)
    assert db.get(CodeAgentTaskDispatchOutbox, record_id).status == "publishing"
    assert runtime.redis_client.xlen(runtime.settings.redis_codeagent_stream) == 1
    assert flush_task_dispatch_outbox(db, now=now + timedelta(seconds=61)) == 1
    assert flush_task_dispatch_outbox(db, now=now + timedelta(seconds=62)) == 0
    messages = [read_codeagent_task_message("integration-worker") for _ in range(2)]
    assert [message.task_id for message in messages] == [task_id, task_id]
    assert len({message.message_id for message in messages}) == 2
    assert all(acknowledge_codeagent_task_message(message.message_id) == 1 for message in messages)
    assert runtime.redis_client.xpending(runtime.settings.redis_codeagent_stream,
        runtime.settings.redis_codeagent_group)["pending"] == 0
    assert db.get(CodeAgentTaskDispatchOutbox, record_id).status == "published"


def test_postgres_parallel_outbox_publishers_deliver_once(durable_task, bound_test_runtime):
    db, task, request = durable_task
    runtime = bound_test_runtime
    record_id = queued_intent(db, task)
    task_id = task.id
    db.rollback()
    barrier, accepted, release = threading.Barrier(2), threading.Event(), threading.Event()

    def publish(task_id, **kwargs):
        enqueue_codeagent_task(task_id, **kwargs)
        accepted.set()
        assert release.wait(timeout=10)

    def flush():
        with runtime.session_factory() as thread_db, bind_runtime(runtime):
            barrier.wait(timeout=5)
            return flush_task_dispatch_outbox(thread_db, publisher=publish)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(flush), pool.submit(flush)}
        try:
            assert accepted.wait(timeout=8)
            completed, pending = wait(futures, timeout=8, return_when=FIRST_COMPLETED)
            assert len(completed) == len(pending) == 1
            assert next(iter(completed)).result() == 0
        finally:
            release.set()
        assert sorted(f.result(timeout=8) for f in futures) == [0, 1]
    entries = runtime.redis_client.xrange(runtime.settings.redis_codeagent_stream)
    assert len(entries) == 1 and entries[0][1]["task_id"] == task_id
    db.expire_all()
    assert db.get(CodeAgentTaskDispatchOutbox, record_id).status == "published"
