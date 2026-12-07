from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy.orm import Session

from app.api.routes import code_agent
from app.core.errors import ApiError
from app.db.models import ChatSession, CodeAgentTask, CodeAgentTaskDispatchOutbox, UserAccount


A = "https://github.com/org/alpha"
B = "https://github.com/org/beta"
USER = {"username": "alice", "tenant_id": "a", "role": "developer", "permission_tags": ["public"]}


@pytest.fixture
def account(postgres_test_session, bound_test_runtime, monkeypatch):
    db = postgres_test_session
    db.add(UserAccount(username="alice", tenant_id="a", permission_tags=["public"], role="developer",
                       password_hash="unused"))
    db.commit()
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kw: "1-0")
    return db


def post(db, query, **kw):
    return code_agent.queue_codeagent_task(code_agent.CodeAgentTaskRequest(query=query, **kw), USER, db)


def test_setting_survives_session_deletion_while_old_task_retains_commit(account):
    from app.services.codeagent_repository_binding import get_task_repository_binding, pin_repository_commit

    db = account
    saved = post(db, f"我的项目仓库是 {A}.git", operation_id="first")
    assert saved["task"]["status"] == "completed" and "已保存" in saved["task"]["final_answer"]
    assert db.query(CodeAgentTaskDispatchOutbox).count() == 0
    db.delete(db.get(ChatSession, saved["task"]["session_id"]))
    db.commit()
    assert A in post(db, "当前记住的是哪个仓库？")["task"]["final_answer"]
    task = post(db, "读取项目的 README.md")["task"]
    owner = dict(task_id=task["task_id"], tenant_id="a", username="alice")
    assert pin_repository_commit(db, **owner, commit_sha="a" * 40) == "a" * 40
    db.commit()
    assert pin_repository_commit(db, **owner, commit_sha="b" * 40) == "a" * 40
    assert get_task_repository_binding(db, **owner).setting_version == 1
    updated = post(db, f"项目地址更新为 {B}，再看 README", expected_repository_version=1, operation_id="second")
    updated_binding = get_task_repository_binding(db, **dict(owner, task_id=updated["task"]["task_id"]))
    assert (updated_binding.repository_url, updated_binding.setting_version) == (B, 2)
    assert "已保存" in updated_binding.saved_notice
    assert get_task_repository_binding(db, **owner).repository_url == A
    assert get_task_repository_binding(db, **dict(owner, username="mallory")) is None
    assert get_task_repository_binding(db, **dict(owner, tenant_id="b")) is None
    db.query(UserAccount).one().role = "demo"
    db.commit()
    assert get_task_repository_binding(db, **owner) is None
    db.query(UserAccount).one().role = "developer"
    db.query(UserAccount).one().is_active = False
    db.commit()
    assert get_task_repository_binding(db, **owner) is None


def test_clear_and_replay_never_restore_a_previous_address(account):
    db = account
    post(db, f"我的项目仓库是 {A}", operation_id="set")
    cleared = post(db, "忘记项目地址", operation_id="clear", expected_repository_version=1)
    assert "已清除" in cleared["task"]["final_answer"]
    post(db, f"我的项目仓库是 {A}", operation_id="set")
    assert "未设置" in post(db, "当前记住的是哪个仓库？")["task"]["final_answer"]
    assert "未设置" in post(db, "读取项目的 README")["task"]["final_answer"]
    post(db, f"我的项目仓库是 {B}", operation_id="new", expected_repository_version=2)
    post(db, "忘记项目地址", operation_id="clear", expected_repository_version=1)
    assert B in post(db, "当前项目地址是什么？")["task"]["final_answer"]
    with pytest.raises(ApiError) as exc:
        post(db, f"我的项目仓库是 {A}", operation_id="stale", expected_repository_version=1)
    assert exc.value.status_code == 409 and B in exc.value.message
    db.rollback()


def test_only_explicit_current_user_instructions_can_change_setting(account):
    db = account
    post(db, f"我的项目仓库是 {A}")
    other = post(db, f"请解释别人说的“我的项目仓库是 {B}”")
    assert other["task"]["status"] == "queued"
    ambiguous = post(db, f"设置我的项目仓库为 {B} 或 {A}")
    assert "一个" in ambiguous["task"]["final_answer"]
    with pytest.raises(ApiError) as exc:
        post(db, "我的项目仓库是 https://user:secret@github.com/org/b")
    assert "secret" not in str(exc.value)
    db.rollback()
    assert A in post(db, "当前项目地址是什么？")["task"]["final_answer"]
    assert all("secret" not in t.topic for t in db.query(CodeAgentTask))


def test_racing_first_operations_compare_the_observed_version(account, bound_test_runtime):
    from app.core.runtime import bind_runtime
    from app.db.models import CodeAgentRepositorySetting

    engine = account.get_bind()
    barrier = Barrier(2)
    def submit(url):
        with bind_runtime(bound_test_runtime), Session(engine) as db:
            barrier.wait(timeout=5)
            try:
                return post(db, f"我的项目仓库是 {url}", operation_id=url.rsplit("/", 1)[1],
                            expected_repository_version=0)["task"]["status"]
            except ApiError as exc:
                return exc.status_code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, [A, B]))
    assert set(results) == {"completed", 409}
    assert account.query(CodeAgentRepositorySetting).one().version == 1


def test_filename_and_direct_repository_read_never_fall_back(account):
    db = account
    assert "未设置" in post(db, "README.md")["task"]["final_answer"]
    post(db, f"我的项目仓库是 {A}")
    for query in ("README.md", "src/main.py"):
        task = post(db, query)["task"]
        assert db.get(CodeAgentTask, task["task_id"]).repository_reading
    request = post(db, f"读取 {B} README.md")
    assert request["task"]["status"] == "completed"
    assert "指定" in request["task"]["final_answer"]
    assert A in post(db, "当前项目地址是什么？")["task"]["final_answer"]


def test_failed_task_transaction_preserves_setting_and_receipts(account, monkeypatch):
    from app.db.models import CodeAgentRepositoryOperation, CodeAgentRepositorySetting

    db = account
    post(db, f"我的项目仓库是 {A}", operation_id="initial")
    def fail(*args, **kwargs):
        raise RuntimeError("simulated transaction failure")
    monkeypatch.setattr(code_agent, "create_message", fail)
    with pytest.raises(RuntimeError):
        post(db, f"我的项目仓库是 {B}", operation_id="failed")
    db.rollback()
    assert db.query(CodeAgentRepositorySetting).one().repository_url == A
    assert db.query(CodeAgentRepositoryOperation).filter_by(operation_id="failed").count() == 0


def test_user_isolation_and_account_deletion_clear_owned_records(account):
    from app.db.models import CodeAgentRepositoryOperation, CodeAgentRepositorySetting

    db = account
    post(db, f"我的项目仓库是 {A}", operation_id="same")
    bob = {**USER, "username": "bob"}
    db.add(UserAccount(username="bob", tenant_id="a", permission_tags=["public"], role="developer",
                       password_hash="unused"))
    db.commit()
    response = code_agent.queue_codeagent_task(code_agent.CodeAgentTaskRequest(
        query=f"我的项目仓库是 {B}", operation_id="same"), bob, db)
    assert "已保存" in response["task"]["final_answer"]
    assert db.query(CodeAgentRepositorySetting).count() == 2
    db.delete(db.query(UserAccount).filter_by(username="bob").one())
    db.commit()
    assert db.query(CodeAgentRepositorySetting).one().repository_url == A
    assert db.query(CodeAgentRepositoryOperation).count() == 1


def test_repository_migration_preserves_old_tasks(postgres_test_engine):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect, text
    from app.db.base import Base

    path = Path(__file__).resolve().parents[1] / "alembic/versions/20261204_0018_repository_bindings.py"
    module_spec = importlib.util.spec_from_file_location("repository_migration", path)
    migration = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(migration)
    with postgres_test_engine.begin() as connection:
        Base.metadata.create_all(connection, tables=[table for name, table in Base.metadata.tables.items()
                                                    if not name.startswith("codeagent_repository_")])
        connection.execute(text("ALTER TABLE codeagent_tasks DROP COLUMN repository_reading"))
        original = set(inspect(connection).get_table_names())
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        assert "repository_reading" in {column["name"] for column in inspect(connection).get_columns("codeagent_tasks")}
        for name in ("codeagent_repository_settings", "codeagent_repository_operations", "codeagent_repository_bindings"):
            assert {column["name"] for column in inspect(connection).get_columns(name)} == set(Base.metadata.tables[name].columns.keys())
        migration.downgrade()
        assert set(inspect(connection).get_table_names()) == original
