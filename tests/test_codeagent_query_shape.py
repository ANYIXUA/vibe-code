from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask
from app.services.persistence import (
    count_owned_codeagent_tasks_by_status,
    list_owned_codeagent_tasks,
)


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


class _SqlCapture:
    def __init__(self) -> None:
        self.selects: list[str] = []

    def clear(self) -> None:
        self.selects.clear()


@pytest.fixture
def db(bound_test_runtime) -> Iterator[Session]:
    Base.metadata.create_all(bind=bound_test_runtime.engine)
    session = bound_test_runtime.session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def sql_capture(db: Session) -> Iterator[_SqlCapture]:
    capture = _SqlCapture()
    engine = db.get_bind()
    assert isinstance(engine, Engine)

    def _capture_select(
        _connection,
        _cursor,
        statement: str,
        _parameters,
        _context,
        _executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            capture.selects.append(statement)

    event.listen(engine, "before_cursor_execute", _capture_select)
    try:
        yield capture
    finally:
        event.remove(engine, "before_cursor_execute", _capture_select)


def _make_tasks(
    db: Session,
    statuses: list[str],
    *,
    owner_username: str = "alice",
    tenant_id: str = "tenant-a",
    is_deleted: bool = False,
) -> None:
    session = ChatSession(owner_username=owner_username, tenant_id=tenant_id)
    db.add(session)
    db.flush()
    db.add_all(
        [
            CodeAgentTask(
                session_id=session.id,
                requested_by=owner_username,
                topic=f"query-shape-{index}",
                tenant_id=tenant_id,
                status=status,
                is_deleted=is_deleted,
            )
            for index, status in enumerate(statuses)
        ]
    )
    db.commit()


def test_status_counts_are_grouped_in_database_and_preserve_scope(
    db: Session,
    sql_capture: _SqlCapture,
) -> None:
    _make_tasks(
        db,
        [
            "queued",
            "queued",
            "running",
            "completed",
            "waiting_confirmation",
            "future_audit_state",
        ],
    )
    _make_tasks(db, ["failed"], tenant_id="tenant-b")
    _make_tasks(db, ["failed"], owner_username="bob")
    _make_tasks(db, ["failed"], is_deleted=True)
    sql_capture.clear()

    counts = count_owned_codeagent_tasks_by_status(
        db,
        "alice",
        tenant_id="tenant-a",
    )

    assert counts == {
        "queued": 2,
        "running": 1,
        "completed": 1,
        "failed": 0,
        "waiting_confirmation": 1,
        "future_audit_state": 1,
    }
    assert len(sql_capture.selects) == 1
    statement = " ".join(sql_capture.selects[0].upper().split())
    assert "COUNT(" in statement
    assert "GROUP BY" in statement


def test_status_counts_zero_fill_canonical_statuses_for_empty_scope(
    db: Session,
    sql_capture: _SqlCapture,
) -> None:
    counts = count_owned_codeagent_tasks_by_status(
        db,
        "alice",
        tenant_id="tenant-a",
    )

    assert counts == {
        "queued": 0,
        "running": 0,
        "completed": 0,
        "failed": 0,
    }
    assert len(sql_capture.selects) == 1


def test_status_count_query_shape_is_constant_for_large_scope(
    db: Session,
    sql_capture: _SqlCapture,
) -> None:
    _make_tasks(db, ["queued"] * 300)
    sql_capture.clear()

    counts = count_owned_codeagent_tasks_by_status(
        db,
        "alice",
        tenant_id="tenant-a",
    )

    assert counts["queued"] == 300
    assert len(sql_capture.selects) == 1
    statement = " ".join(sql_capture.selects[0].upper().split())
    assert "COUNT(" in statement
    assert "GROUP BY" in statement


@pytest.mark.parametrize("row_count", [0, 30])
def test_task_list_statement_count_does_not_grow_with_row_count(
    db: Session,
    sql_capture: _SqlCapture,
    row_count: int,
) -> None:
    if row_count:
        _make_tasks(db, ["queued"] * row_count)
        sql_capture.clear()

    tasks = list_owned_codeagent_tasks(
        db,
        "alice",
        tenant_id="tenant-a",
        limit=100,
    )

    assert len(tasks) == row_count
    assert len(sql_capture.selects) == 1


def test_task_list_limit_uses_one_select_for_large_scope(
    db: Session,
    sql_capture: _SqlCapture,
) -> None:
    _make_tasks(db, ["queued"] * 150)
    sql_capture.clear()

    tasks = list_owned_codeagent_tasks(
        db,
        "alice",
        tenant_id="tenant-a",
        limit=150,
    )

    assert len(tasks) == 100
    assert len(sql_capture.selects) == 1
