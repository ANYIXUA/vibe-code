from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes.code_agent import get_codeagent_runtime_status, list_codeagent_tasks_for_user
from app.core.runtime import bind_runtime
from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


def _make_test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _make_task(db, requested_by: str, topic: str, status: str = "queued") -> CodeAgentTask:
    session = ChatSession(owner_username=requested_by, title=f"{topic} session")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by=requested_by,
        topic=topic,
        agent_name="general",
        status=status,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


class FakeRedis:
    def xlen(self, name: str) -> int:
        return {
            "codeagent_tasks_stream": 7,
            "codeagent_tasks_dlq": 2,
        }[name]

    def xpending(self, name: str, groupname: str) -> dict[str, int]:
        assert name == "codeagent_tasks_stream"
        assert groupname == "codeagent_workers"
        return {"pending": 3}

    def zcard(self, name: str) -> int:
        assert name == "codeagent_tasks_retry_schedule"
        return 4


def test_list_tasks_endpoint_returns_only_owned_tasks() -> None:
    db = _make_test_db()
    first = _make_task(db, "alice", "第一个任务", status="completed")
    second = _make_task(db, "alice", "第二个任务", status="running")
    _make_task(db, "bob", "其他用户任务", status="failed")

    response = list_codeagent_tasks_for_user(
        current_user={
            "username": "alice",
            "role": "developer",
            "tenant_id": "default",
            "permission_tags": ["public"],
        },
        db=db,
    )

    task_ids = [task["task_id"] for task in response["tasks"]]
    assert response["requested_by"] == "alice"
    assert response["total"] == 2
    assert task_ids == [second.id, first.id]
    assert all(task["requested_by"] == "alice" for task in response["tasks"])


def test_list_tasks_endpoint_filters_status() -> None:
    db = _make_test_db()
    _make_task(db, "alice", "排队任务", status="queued")
    running = _make_task(db, "alice", "运行任务", status="running")

    response = list_codeagent_tasks_for_user(
        status_filter="running",
        current_user={
            "username": "alice",
            "role": "developer",
            "tenant_id": "default",
            "permission_tags": ["public"],
        },
        db=db,
    )

    assert [task["task_id"] for task in response["tasks"]] == [running.id]
    assert response["total"] == 1


def test_runtime_status_reports_task_counts_and_queue_metrics(bound_test_runtime) -> None:
    db = _make_test_db()
    _make_task(db, "alice", "排队任务", status="queued")
    _make_task(db, "alice", "运行任务", status="running")
    _make_task(db, "bob", "其他用户失败任务", status="failed")

    runtime = replace(bound_test_runtime, redis_client=FakeRedis())
    with bind_runtime(runtime):
        response = get_codeagent_runtime_status(
            current_user={
                "username": "alice",
                "role": "admin",
                "tenant_id": "default",
                "permission_tags": ["public"],
            },
            db=db,
        )

    assert response["requested_by"] == "alice"
    assert response["task_status"] == {
        "queued": 1,
        "running": 1,
        "completed": 0,
        "failed": 0,
    }
    assert response["queue"] == {
        "stream": "codeagent_tasks_stream",
        "consumer_group": "codeagent_workers",
        "stream_length": 7,
        "pending": 3,
        "retry_schedule": "codeagent_tasks_retry_schedule",
        "retry_scheduled": 4,
        "dlq_stream": "codeagent_tasks_dlq",
        "dlq_length": 2,
    }


def test_runtime_status_rejects_roles_without_runtime_domain() -> None:
    db = _make_test_db()

    with pytest.raises(HTTPException) as exc:
        get_codeagent_runtime_status(
            current_user={"username": "alice", "role": "user"},
            db=db,
        )

    assert exc.value.status_code == 403
