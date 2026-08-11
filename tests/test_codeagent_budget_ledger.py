from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db.models import (
    CodeAgentAuditOutbox,
    CodeAgentBudgetRecord,
    CodeAgentTask,
    CodeAgentToolCall,
    ChatSession,
)
from app.services.codeagent_budget_ledger import (
    evaluate_and_consume_budget,
    clear_budget_policy_cache,
    load_budget_policy,
)
from app.services.policy_availability import PolicyUnavailableError


@pytest.fixture(autouse=True)
def _clear_policy() -> None:
    clear_budget_policy_cache()
    yield
    clear_budget_policy_cache()


def _write_policy(path: Path, buckets: list[dict]) -> None:
    path.write_text(
        json.dumps({"version": "20260811-01", "buckets": buckets}),
        encoding="utf-8",
    )


def _engine(url: str = "sqlite:///:memory:"):
    engine = create_engine(url, connect_args={"timeout": 10} if url != "sqlite:///:memory:" else {})
    Base.metadata.create_all(engine)
    return engine


def _task_and_call(db, *, call_id: str = "call-1", tool_name: str = "apply_patch"):
    task = db.query(CodeAgentTask).first()
    if task is None:
        session = ChatSession(owner_username="alice", tenant_id="tenant-a")
        db.add(session)
        db.flush()
        task = CodeAgentTask(
            session_id=session.id,
            requested_by="alice",
            topic="budget",
            agent_name="general",
            tenant_id="tenant-a",
            permission_tags=["public", "workspace:write"],
        )
        db.add(task)
        db.flush()
    call = CodeAgentToolCall(
        tenant_id=task.tenant_id,
        task_id=task.id,
        session_id=task.session_id,
        tool_call_id=call_id,
        requested_by=task.requested_by,
        agent_name=task.agent_name,
        tool_name=tool_name,
        permission_tags=list(task.permission_tags),
        status="received",
        arguments_hash=call_id,
        normalized_arguments={},
        policy_version="test",
        permission_action="allow",
        result_summary={},
    )
    db.add(call)
    db.commit()
    return task, call


def test_count_budget_consumes_once_for_same_canonical_tool_call(tmp_path: Path) -> None:
    policy_path = tmp_path / "budget.json"
    _write_policy(
        policy_path,
        [
            {
                "name": "patch-writes",
                "window": "task",
                "limit": 2,
                "unit": "count",
                "on_exceed": "deny",
                "contributors": [{"tools": ["apply_patch"]}],
            }
        ],
    )
    db = sessionmaker(bind=_engine(), autoflush=False, autocommit=False)()
    task, call = _task_and_call(db)

    first = evaluate_and_consume_budget(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call=call,
        tool_name=call.tool_name,
        path=policy_path,
    )
    db.commit()
    replay = evaluate_and_consume_budget(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call=call,
        tool_name=call.tool_name,
        path=policy_path,
    )
    db.commit()

    assert first.allowed is True
    assert first.usages[0].used == 0
    assert first.usages[0].requested == 1
    assert replay.allowed is True
    assert db.query(CodeAgentBudgetRecord).count() == 1
    assert db.query(CodeAgentAuditOutbox).filter_by(event_type="budget_consumed").count() == 1


def test_seconds_budget_uses_configured_pre_execution_reservation(tmp_path: Path) -> None:
    policy_path = tmp_path / "budget.json"
    _write_policy(
        policy_path,
        [
            {
                "name": "sandbox-seconds",
                "window": "task",
                "limit": 120,
                "unit": "seconds",
                "on_exceed": "deny",
                "contributors": [{"tools": ["run_test"], "amount": 30}],
            }
        ],
    )
    db = sessionmaker(bind=_engine(), autoflush=False, autocommit=False)()
    task, call = _task_and_call(db, tool_name="run_test")

    check = evaluate_and_consume_budget(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call=call,
        tool_name=call.tool_name,
        path=policy_path,
    )
    db.commit()

    record = db.query(CodeAgentBudgetRecord).one()
    assert check.allowed is True
    assert record.unit == "seconds"
    assert record.amount == 30


def test_hard_limit_denies_without_creating_second_record(tmp_path: Path) -> None:
    policy_path = tmp_path / "budget.json"
    _write_policy(
        policy_path,
        [
            {
                "name": "patch-writes",
                "window": "task",
                "limit": 1,
                "unit": "count",
                "on_exceed": "deny",
                "contributors": [{"tools": ["apply_patch"]}],
            }
        ],
    )
    db = sessionmaker(bind=_engine(), autoflush=False, autocommit=False)()
    task, first_call = _task_and_call(db, call_id="call-1")
    evaluate_and_consume_budget(db, tenant_id=task.tenant_id, task_id=task.id, tool_call=first_call, tool_name="apply_patch", path=policy_path)
    db.commit()
    _, second_call = _task_and_call(db, call_id="call-2")

    denied = evaluate_and_consume_budget(db, tenant_id=task.tenant_id, task_id=task.id, tool_call=second_call, tool_name="apply_patch", path=policy_path)
    db.commit()

    assert denied.allowed is False
    assert denied.requires_approval is False
    assert denied.exceeded[0].used == 1
    assert denied.exceeded[0].limit == 1
    assert db.query(CodeAgentBudgetRecord).count() == 1
    assert db.query(CodeAgentAuditOutbox).filter_by(event_type="budget_exceeded").count() == 1


def test_require_approval_consumes_once_after_explicit_overage_approval(tmp_path: Path) -> None:
    policy_path = tmp_path / "budget.json"
    _write_policy(
        policy_path,
        [
            {
                "name": "sandbox-executions",
                "window": "task",
                "limit": 1,
                "unit": "count",
                "on_exceed": "require_approval",
                "contributors": [{"tools": ["run_test"]}],
            }
        ],
    )
    db = sessionmaker(bind=_engine(), autoflush=False, autocommit=False)()
    task, first_call = _task_and_call(db, call_id="call-1", tool_name="run_test")
    evaluate_and_consume_budget(db, tenant_id=task.tenant_id, task_id=task.id, tool_call=first_call, tool_name="run_test", path=policy_path)
    db.commit()
    _, second_call = _task_and_call(db, call_id="call-2", tool_name="run_test")

    waiting = evaluate_and_consume_budget(db, tenant_id=task.tenant_id, task_id=task.id, tool_call=second_call, tool_name="run_test", path=policy_path)
    assert waiting.allowed is False
    assert waiting.requires_approval is True
    assert db.query(CodeAgentBudgetRecord).count() == 1
    approved = evaluate_and_consume_budget(db, tenant_id=task.tenant_id, task_id=task.id, tool_call=second_call, tool_name="run_test", approved_overage=True, path=policy_path)
    db.commit()

    assert approved.allowed is True
    assert db.query(CodeAgentBudgetRecord).count() == 2
    assert db.query(CodeAgentAuditOutbox).filter_by(event_type="budget_approved").count() == 1


def test_approval_does_not_cover_a_newly_exceeded_bucket(tmp_path: Path) -> None:
    policy_path = tmp_path / "budget.json"
    _write_policy(
        policy_path,
        [
            {
                "name": name,
                "window": "task",
                "limit": 1,
                "unit": "count",
                "on_exceed": "require_approval",
                "contributors": [{"tools": ["run_test"]}],
            }
            for name in ("bucket-a", "bucket-b")
        ],
    )
    db = sessionmaker(bind=_engine(), autoflush=False, autocommit=False)()
    task, first_call = _task_and_call(db, call_id="call-1", tool_name="run_test")
    evaluate_and_consume_budget(db, tenant_id=task.tenant_id, task_id=task.id, tool_call=first_call, tool_name="run_test", path=policy_path)
    db.commit()
    _, second_call = _task_and_call(db, call_id="call-2", tool_name="run_test")

    check = evaluate_and_consume_budget(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call=second_call,
        tool_name="run_test",
        approved_overage=True,
        approved_bucket_names=frozenset({"bucket-a"}),
        path=policy_path,
    )

    assert check.allowed is False
    assert check.requires_approval is True
    assert {usage.bucket_name for usage in check.exceeded} == {"bucket-a", "bucket-b"}
    assert db.query(CodeAgentBudgetRecord).count() == 2


def test_rolling_window_ignores_expired_records(tmp_path: Path) -> None:
    policy_path = tmp_path / "budget.json"
    _write_policy(
        policy_path,
        [
            {
                "name": "rolling-tests",
                "window": {"type": "rolling", "hours": 1},
                "limit": 1,
                "unit": "count",
                "on_exceed": "deny",
                "contributors": [{"tools": ["run_test"]}],
            }
        ],
    )
    db = sessionmaker(bind=_engine(), autoflush=False, autocommit=False)()
    task, old_call = _task_and_call(db, call_id="old", tool_name="run_test")
    db.add(
        CodeAgentBudgetRecord(
            tenant_id=task.tenant_id,
            task_id=task.id,
            bucket_name="rolling-tests",
            tool_call_id=old_call.id,
            unit="count",
            amount=1,
            window_key="rolling:1:old",
            created_at=datetime(2026, 8, 11, 8, tzinfo=timezone.utc),
        )
    )
    db.commit()
    _, current_call = _task_and_call(db, call_id="current", tool_name="run_test")

    check = evaluate_and_consume_budget(
        db,
        tenant_id=task.tenant_id,
        task_id=task.id,
        tool_call=current_call,
        tool_name="run_test",
        path=policy_path,
        now=datetime(2026, 8, 11, 10, tzinfo=timezone.utc),
    )
    db.commit()

    assert check.allowed is True
    assert check.usages[0].used == 0


def test_concurrent_calls_cannot_both_cross_one_count_limit(tmp_path: Path) -> None:
    policy_path = tmp_path / "budget.json"
    _write_policy(
        policy_path,
        [
            {
                "name": "single-run",
                "window": "task",
                "limit": 1,
                "unit": "count",
                "on_exceed": "deny",
                "contributors": [{"tools": ["run_test"]}],
            }
        ],
    )
    engine = _engine(f"sqlite:///{tmp_path / 'budget.db'}")
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    setup = factory()
    task, first = _task_and_call(setup, call_id="call-a", tool_name="run_test")
    _, second = _task_and_call(setup, call_id="call-b", tool_name="run_test")
    task_id, tenant_id, first_id, second_id = task.id, task.tenant_id, first.id, second.id
    setup.close()

    def consume(call_db_id: str) -> bool:
        db = factory()
        try:
            call = db.query(CodeAgentToolCall).filter_by(id=call_db_id).one()
            check = evaluate_and_consume_budget(db, tenant_id=tenant_id, task_id=task_id, tool_call=call, tool_name="run_test", path=policy_path)
            db.commit()
            return check.allowed
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(consume, [first_id, second_id]))

    verify = factory()
    assert sorted(outcomes) == [False, True]
    assert verify.query(CodeAgentBudgetRecord).count() == 1


def test_invalid_or_missing_budget_policy_fails_closed(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid.json"
    _write_policy(
        invalid,
        [
            {
                "name": "bad-seconds",
                "window": "task",
                "limit": 10,
                "unit": "seconds",
                "on_exceed": "deny",
                "contributors": [{"tools": ["run_test"]}],
            }
        ],
    )

    with pytest.raises(PolicyUnavailableError):
        load_budget_policy(invalid)
    with pytest.raises(PolicyUnavailableError):
        load_budget_policy(tmp_path / "missing.json")
