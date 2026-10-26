# CodeAgent Critical Reliability Fixes Implementation Plan

> **历史归档（2026-07-16）：** 本文记录 `dynamic-agent-v1` 切换前的可靠性修复过程，所列固定 Planner/Executor 模块和部分测试文件已删除，命令不可再作为当前实施或发布依据。当前架构、验收与运维入口分别以 `docs/codeagent-architecture.md`、`README.md` 和 `docs/runbook.md` 为准。

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复等待确认、重试事件、Worker 租约、SSE 资源占用、MCP 背压和仓库工具沙盒六类严重问题，并创建代码讲解/审计双模式个人 Skill `explaining-auditing-agent-backends`。

**Architecture:** PostgreSQL 继续作为任务和事件事实源；Redis Streams 继续只承担至少一次投递。通过 Attempt-aware 事件、持久等待状态和数据库租约完善 Worker 状态机；SSE 使用短 Session 异步轮询；MCP 和仓库工具分别增加背压与资源/路径边界。

**Tech Stack:** Python 3.12、FastAPI、SQLAlchemy 2、Alembic、Redis Streams、LangGraph、MCP Python SDK、pytest、Codex Skills。

## Global Constraints

- 保留现有 `POST /api/v1/code-agent/tasks`、任务详情和 `after_sequence` SSE 协议。
- 不实现 Transactional Outbox、长期事件归档、Redis 保留策略和独立审批服务。
- 不覆盖或清理当前工作树中的用户改动。
- 所有生产代码修改前必须先运行对应失败测试并确认失败原因正确。
- Windows 测试统一使用仓库 `.venv` 和 `.tmp/pytest` 临时目录。
- 个人 Skill 安装到 `C:\Users\10039\.codex\skills\explaining-auditing-agent-backends`。

---

### Task 1: Attempt-aware 任务事件模型

**Files:**
- Modify: `app/db/models.py`
- Modify: `app/services/persistence.py`
- Create: `alembic/versions/20260711_0004_task_attempts_and_leases.py`
- Modify: `tests/test_codeagent_task_events.py`

**Interfaces:**
- Produces: `get_last_codeagent_task_event_sequence(db, task_id) -> int`
- Produces: `create_codeagent_task_event(..., attempt: int | None = None) -> CodeAgentTaskEvent`
- Produces model fields `CodeAgentTaskEvent.attempt`, `workflow_sequence`
- Produces model fields `CodeAgentTask.lease_owner`, `lease_expires_at`

- [ ] **Step 1: Write failing event-attempt tests**

```python
def test_task_events_keep_same_workflow_sequence_from_two_attempts() -> None:
    db = _make_test_db()
    task = _make_task(db)

    first = create_codeagent_task_event(
        db,
        task,
        {
            "sequence": 1,
            "workflow_sequence": 1,
            "attempt": 1,
            "event": "attempt_failed",
            "stage": "workflow",
            "message": "attempt one",
        },
    )
    second = create_codeagent_task_event(
        db,
        task,
        {
            "sequence": 2,
            "workflow_sequence": 1,
            "attempt": 2,
            "event": "completed",
            "stage": "workflow",
            "message": "attempt two",
        },
    )

    assert first.id != second.id
    assert [(first.attempt, first.workflow_sequence), (second.attempt, second.workflow_sequence)] == [
        (1, 1),
        (2, 1),
    ]
    assert get_last_codeagent_task_event_sequence(db, task.id) == 2
```

- [ ] **Step 2: Run RED test**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' tests/test_codeagent_task_events.py::test_task_events_keep_same_workflow_sequence_from_two_attempts -q
```

Expected: FAIL because `attempt`, `workflow_sequence`, or `get_last_codeagent_task_event_sequence` does not exist.

- [ ] **Step 3: Add model fields and migration**

```python
class CodeAgentTask(Base):
    lease_owner: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )


class CodeAgentTaskEvent(Base):
    __table_args__ = (
        UniqueConstraint(
            "task_id", "attempt", "workflow_sequence",
            name="uq_codeagent_task_events_attempt_sequence",
        ),
        Index("ix_codeagent_task_events_task_sequence", "task_id", "sequence"),
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    workflow_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
```

Use this migration body so existing rows are backfilled before NOT NULL is enforced:

```python
revision = "20260711_0004"
down_revision = "20260602_0003"


def upgrade() -> None:
    op.add_column("codeagent_tasks", sa.Column("lease_owner", sa.String(160), nullable=True))
    op.add_column(
        "codeagent_tasks",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_codeagent_tasks_lease_owner", "codeagent_tasks", ["lease_owner"])
    op.create_index(
        "ix_codeagent_tasks_lease_expires_at",
        "codeagent_tasks",
        ["lease_expires_at"],
    )

    op.add_column("codeagent_task_events", sa.Column("attempt", sa.Integer(), nullable=True))
    op.add_column(
        "codeagent_task_events",
        sa.Column("workflow_sequence", sa.Integer(), nullable=True),
    )
    op.execute("UPDATE codeagent_task_events SET attempt = 1 WHERE attempt IS NULL")
    op.execute(
        "UPDATE codeagent_task_events SET workflow_sequence = sequence "
        "WHERE workflow_sequence IS NULL"
    )
    op.alter_column("codeagent_task_events", "attempt", nullable=False)
    op.alter_column("codeagent_task_events", "workflow_sequence", nullable=False)
    op.drop_constraint(
        "uq_codeagent_task_events_task_sequence",
        "codeagent_task_events",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_codeagent_task_events_attempt_sequence",
        "codeagent_task_events",
        ["task_id", "attempt", "workflow_sequence"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_codeagent_task_events_attempt_sequence",
        "codeagent_task_events",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_codeagent_task_events_task_sequence",
        "codeagent_task_events",
        ["task_id", "sequence"],
    )
    op.drop_column("codeagent_task_events", "workflow_sequence")
    op.drop_column("codeagent_task_events", "attempt")
    op.drop_index("ix_codeagent_tasks_lease_expires_at", table_name="codeagent_tasks")
    op.drop_index("ix_codeagent_tasks_lease_owner", table_name="codeagent_tasks")
    op.drop_column("codeagent_tasks", "lease_expires_at")
    op.drop_column("codeagent_tasks", "lease_owner")
```

- [ ] **Step 4: Implement persistence helpers**

```python
from sqlalchemy import func


def get_last_codeagent_task_event_sequence(db: Session, task_id: str) -> int:
    return int(
        db.query(func.max(CodeAgentTaskEvent.sequence))
        .filter(CodeAgentTaskEvent.task_id == task_id)
        .scalar()
        or 0
    )


def create_codeagent_task_event(db, task, event_payload):
    sequence = int(event_payload.get("sequence") or 0)
    attempt = max(1, int(event_payload.get("attempt") or 1))
    workflow_sequence = int(event_payload.get("workflow_sequence") or sequence)
    existing = db.query(CodeAgentTaskEvent).filter(
        CodeAgentTaskEvent.task_id == task.id,
        CodeAgentTaskEvent.attempt == attempt,
        CodeAgentTaskEvent.workflow_sequence == workflow_sequence,
    ).one_or_none()
    if existing:
        return existing
    event = CodeAgentTaskEvent(
        task_id=task.id,
        session_id=task.session_id,
        requested_by=task.requested_by,
        sequence=sequence,
        attempt=attempt,
        workflow_sequence=workflow_sequence,
        event=str(event_payload.get("event") or "message"),
        stage=str(event_payload.get("stage") or "workflow"),
        message=str(event_payload.get("message") or ""),
        payload=dict(event_payload),
    )
    db.add(event)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return db.query(CodeAgentTaskEvent).filter(
            CodeAgentTaskEvent.task_id == task.id,
            CodeAgentTaskEvent.attempt == attempt,
            CodeAgentTaskEvent.workflow_sequence == workflow_sequence,
        ).one()
    db.refresh(event)
    return event
```

- [ ] **Step 5: Run GREEN event tests**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' tests/test_codeagent_task_events.py -q
```

Expected: all task event tests PASS.

- [ ] **Step 6: Commit Task 1**

```powershell
git add app/db/models.py app/services/persistence.py alembic/versions/20260711_0004_task_attempts_and_leases.py tests/test_codeagent_task_events.py
git commit -m "fix: make task events attempt aware"
```

### Task 2: Worker 暂停和重试事件语义

**Files:**
- Modify: `app/workers/codeagent_worker.py`
- Modify: `app/services/persistence.py`
- Modify: `tests/test_codeagent_task_events.py`
- Create: `tests/test_codeagent_worker.py`

**Interfaces:**
- Produces: `WorkflowOutcome(status, result)`
- Produces: `update_codeagent_task_waiting_confirmation(db, task, payload)`
- Consumes: `get_last_codeagent_task_event_sequence`

- [ ] **Step 1: Write failing Worker pause test**

```python
def test_worker_persists_waiting_confirmation_without_retry(monkeypatch) -> None:
    db, task = _make_worker_task()
    monkeypatch.setattr(worker, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        worker,
        "stream_codeagent_workflow_events",
        lambda *args, **kwargs: iter([
            {
                "sequence": 1,
                "event": "human_confirm_required",
                "stage": "planner",
                "message": "approval required",
            }
        ]),
    )
    retry_calls = []
    monkeypatch.setattr(worker, "schedule_codeagent_task_retry", lambda *a, **k: retry_calls.append(a))

    assert worker.process_queue_message(_queue_message(task.id)) is True
    db.refresh(task)
    assert task.status == "waiting_confirmation"
    assert retry_calls == []
```

- [ ] **Step 2: Write failing retry event test**

```python
def test_retry_attempt_uses_global_sequence_and_non_terminal_failure(monkeypatch) -> None:
    db, task = _make_worker_task(retry_count=1)
    monkeypatch.setattr(
        worker,
        "stream_codeagent_workflow_events",
        lambda *args, **kwargs: iter([
            {"sequence": 1, "event": "failed", "stage": "workflow", "message": "boom"}
        ]),
    )

    with pytest.raises(worker.WorkflowAttemptFailed):
        worker._run_workflow_with_event_persistence(db, task)

    event = db.query(CodeAgentTaskEvent).one()
    assert event.event == "attempt_failed"
    assert event.attempt == 2
    assert event.workflow_sequence == 1
```

- [ ] **Step 3: Run RED Worker tests**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' tests/test_codeagent_worker.py -q
```

Expected: FAIL because pause outcome and attempt-aware Worker behavior are absent.

- [ ] **Step 4: Implement explicit Worker outcomes**

```python
class WorkflowAttemptFailed(RuntimeError):
    pass


class WorkflowOutcome(NamedTuple):
    status: Literal["completed", "waiting_confirmation"]
    result: dict[str, object]


def _run_workflow_with_event_persistence(db, task) -> WorkflowOutcome:
    base_sequence = get_last_codeagent_task_event_sequence(db, task.id)
    attempt = int(task.retry_count or 0) + 1
    for raw_event in _workflow_events_for_task(db, task):
        local_sequence = int(raw_event.get("sequence") or 0)
        stored_event = {
            **raw_event,
            "sequence": base_sequence + local_sequence,
            "workflow_sequence": local_sequence,
            "attempt": attempt,
        }
        if raw_event.get("event") == "failed":
            stored_event["event"] = "attempt_failed"
            create_codeagent_task_event(db, task, stored_event)
            raise WorkflowAttemptFailed(str(raw_event.get("error") or raw_event.get("message")))
        create_codeagent_task_event(db, task, stored_event)
        if raw_event.get("event") == "human_confirm_required":
            return WorkflowOutcome("waiting_confirmation", dict(raw_event))
        if raw_event.get("event") == "completed":
            return WorkflowOutcome("completed", dict(raw_event.get("result") or {}))
    raise WorkflowAttemptFailed("Workflow ended without a terminal outcome.")
```

Implement the two terminal branches explicitly:

```python
outcome = _run_workflow_with_event_persistence(db, task)
if outcome.status == "waiting_confirmation":
    update_codeagent_task_waiting_confirmation(db, task, outcome.result)
    return True

result = outcome.result
update_codeagent_task_success(
    db,
    task,
    result.get("plan", []),
    result.get("findings", []),
    result.get("final_report", ""),
)
create_message(db, task.session_id, "assistant", result.get("final_report", ""), task.requested_by)
return True
```

When retry budget is exhausted, `_schedule_retry_or_dead_letter` calls `create_codeagent_task_event` with the next global sequence and `event="failed"` before moving the task to DLQ.

- [ ] **Step 5: Run GREEN Worker/event/SSE tests**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' tests/test_codeagent_worker.py tests/test_codeagent_task_events.py tests/test_codeagent_sse.py -q
```

Expected: all selected tests PASS.

- [ ] **Step 6: Commit Task 2**

```powershell
git add app/workers/codeagent_worker.py app/services/persistence.py tests/test_codeagent_worker.py tests/test_codeagent_task_events.py
git commit -m "fix: preserve worker pause and retry semantics"
```

### Task 3: Worker 数据库租约

**Files:**
- Modify: `app/services/persistence.py`
- Modify: `app/workers/codeagent_worker.py`
- Modify: `tests/test_codeagent_worker.py`

**Interfaces:**
- Produces: `claim_codeagent_task_lease(db, task_id, worker_id, lease_seconds) -> CodeAgentTask | None`
- Produces: `heartbeat_codeagent_task_lease(...) -> bool`
- Produces: `release_codeagent_task_lease(...) -> bool`

- [ ] **Step 1: Write failing lease ownership tests**

```python
def test_only_one_worker_can_claim_active_task_lease() -> None:
    db, task = _make_worker_task()
    first = claim_codeagent_task_lease(db, task.id, "worker-a", 60)
    second = claim_codeagent_task_lease(db, task.id, "worker-b", 60)
    assert first is not None
    assert second is None


def test_old_worker_cannot_heartbeat_after_lease_owner_changes() -> None:
    db, task = _make_worker_task()
    assert claim_codeagent_task_lease(db, task.id, "worker-a", 60)
    task.lease_owner = "worker-b"
    db.commit()
    assert heartbeat_codeagent_task_lease(db, task.id, "worker-a", 60) is False
```

- [ ] **Step 2: Run RED lease tests**

Expected: FAIL because lease helpers do not exist.

- [ ] **Step 3: Implement atomic lease helpers**

```python
def claim_codeagent_task_lease(db, task_id, worker_id, lease_seconds):
    now = utc_now()
    updated = db.query(CodeAgentTask).filter(
        CodeAgentTask.id == task_id,
        CodeAgentTask.is_deleted.is_(False),
        or_(
            CodeAgentTask.status == "queued",
            and_(
                CodeAgentTask.status == "running",
                CodeAgentTask.lease_expires_at < now,
            ),
        ),
    ).update({
        CodeAgentTask.status: "running",
        CodeAgentTask.lease_owner: worker_id,
        CodeAgentTask.lease_expires_at: now + timedelta(seconds=lease_seconds),
        CodeAgentTask.updated_at: now,
    }, synchronize_session=False)
    db.commit()
    return get_task_by_id(db, task_id) if updated == 1 else None
```

Heartbeat and release use `task_id + lease_owner + status=running` in the WHERE clause and return whether one row was updated.

- [ ] **Step 4: Integrate lease into Worker**

`main()` passes `consumer_name` into `_process_and_ack` and `process_queue_message`. Worker claims before execution, heartbeats after each persisted event, and stops without overwriting state if heartbeat returns false. Recovery only considers expired leases.

- [ ] **Step 5: Run GREEN lease/recovery tests**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' tests/test_codeagent_worker.py tests/test_codeagent_task_events.py -q
```

Expected: all selected tests PASS.

- [ ] **Step 6: Commit Task 3**

```powershell
git add app/services/persistence.py app/workers/codeagent_worker.py tests/test_codeagent_worker.py
git commit -m "fix: protect worker execution with leases"
```

### Task 4: SSE 短 Session 异步轮询

**Files:**
- Modify: `app/api/dependencies/auth.py`
- Modify: `app/api/routes/code_agent.py`
- Modify: `tests/test_codeagent_sse.py`
- Modify: `tests/test_codeagent_task_events.py`

**Interfaces:**
- Produces: `get_current_user_snapshot(token) -> AuthenticatedUser`
- Produces: `_load_task_event_batch(task_id, username, after_sequence) -> tuple[list[dict], str]`

- [ ] **Step 1: Write failing async SSE tests**

```python
def test_task_event_stream_uses_async_generator_and_short_sessions(monkeypatch) -> None:
    opened = []
    closed = []

    class TrackingSession:
        def __enter__(self):
            opened.append(1)
            return self
        def __exit__(self, *args):
            closed.append(1)

    monkeypatch.setattr(code_agent, "SessionLocal", TrackingSession)
    monkeypatch.setattr(
        code_agent,
        "get_owned_task",
        lambda db, task_id, username: SimpleNamespace(id=task_id, status="completed"),
    )
    monkeypatch.setattr(
        code_agent,
        "list_codeagent_task_events",
        lambda *args, **kwargs: [SimpleNamespace(
            sequence=1,
            event="completed",
            stage="workflow",
            message="done",
            payload={"sequence": 1, "event": "completed"},
            created_at=None,
        )],
    )
    response = code_agent.stream_codeagent_task_events_for_task(
        task_id="task-1",
        current_user={"username": "alice", "role": "user"},
    )
    assert inspect.isasyncgen(response.body_iterator)
    assert len(opened) == len(closed)
```

- [ ] **Step 2: Run RED SSE tests**

Expected: FAIL because the endpoint uses a synchronous generator and request-scoped Session.

- [ ] **Step 3: Implement detached auth snapshot**

```python
def get_current_user_snapshot(token: str = Depends(oauth2_scheme)) -> AuthenticatedUser:
    settings = get_settings()
    try:
        payload = decode_access_token(token, settings)
    except JWTError:
        raise unauthorized_error()
    username = str(payload.get("sub") or "")
    with SessionLocal() as db:
        user = get_user_by_username(db, username)
        if not user or not user.is_active:
            raise unauthorized_error()
        return {"username": user.username, "role": user.role}
```

- [ ] **Step 4: Implement async event polling**

```python
def _load_task_event_batch(task_id: str, username: str, after_sequence: int):
    with SessionLocal() as db:
        task = get_owned_task(db, task_id, username)
        if not task:
            raise LookupError("Task not found")
        events = list_codeagent_task_events(
            db,
            task_id,
            username,
            after_sequence=after_sequence,
            limit=100,
        )
        return [serialize_codeagent_task_event(item) for item in events], task.status


async def event_stream():
    last_sequence = max(0, int(after_sequence or 0))
    deadline = time.monotonic() + max(1, min(max_wait_seconds, 300))
    while time.monotonic() < deadline:
        events, task_status = await anyio.to_thread.run_sync(
            _load_task_event_batch,
            task_id,
            current_user["username"],
            last_sequence,
        )
        for event in events:
            last_sequence = max(last_sequence, int(event["sequence"]))
            yield format_sse_event(event)
            if event["event"] in {"completed", "failed"}:
                return
        if task_status in {"completed", "failed"}:
            return
        await asyncio.sleep(0.5)
```

- [ ] **Step 5: Run GREEN SSE/auth tests**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' tests/test_codeagent_sse.py tests/test_codeagent_task_events.py tests/test_security.py -q
```

Expected: all selected tests PASS.

- [ ] **Step 6: Commit Task 4**

```powershell
git add app/api/dependencies/auth.py app/api/routes/code_agent.py tests/test_codeagent_sse.py tests/test_codeagent_task_events.py
git commit -m "fix: release SSE database resources between polls"
```

### Task 5: MCP 背压与执行超时

**Files:**
- Modify: `app/services/codeagent_mcp_client.py`
- Modify: `tests/test_codeagent_mcp_service.py`

**Interfaces:**
- Produces constants `MAX_PENDING_REQUESTS`, `MCP_EXECUTION_TIMEOUT_SECONDS`, `CALLER_TIMEOUT_SECONDS`
- Preserves `call_codeagent_mcp_tool(...) -> MCPToolResult`

- [ ] **Step 1: Write failing MCP queue tests**

```python
def test_mcp_client_rejects_when_request_queue_is_full(monkeypatch) -> None:
    client = _CodeAgentMCPClient(max_pending_requests=1)
    monkeypatch.setattr(client, "_ensure_started", lambda: None)
    client._requests.put(("blocked", {}, Future()))
    result = client.call_tool("error_code_query", {"error_code": "422"})
    assert result.status == "failed"
    assert result.result["data"]["error_type"] == "MCPOverloaded"


@pytest.mark.asyncio
async def test_mcp_session_call_is_cancelled_by_internal_timeout() -> None:
    session = HangingSession()
    future = Future()
    await client._execute_request(session, "tool", {}, future, timeout_seconds=0.01)
    assert isinstance(future.exception(), TimeoutError)
```

- [ ] **Step 2: Run RED MCP tests**

Expected: FAIL because queue capacity injection and internal timeout do not exist.

- [ ] **Step 3: Implement bounded queue and wait_for**

```python
def __init__(self, max_pending_requests: int = MAX_PENDING_REQUESTS) -> None:
    self._requests = queue.Queue(maxsize=max(1, max_pending_requests))


def _enqueue_request(self, request: _Request) -> bool:
    try:
        self._requests.put_nowait(request)
    except queue.Full:
        return False
    return True


async def _execute_request(self, session, tool_name, payload, future, timeout_seconds):
    try:
        response = await asyncio.wait_for(
            session.call_tool(tool_name, payload),
            timeout=timeout_seconds,
        )
    except Exception as exc:
        if not future.cancelled():
            future.set_exception(exc)
    else:
        if not future.cancelled():
            future.set_result(response)
```

- [ ] **Step 4: Run GREEN MCP tests**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' tests/test_codeagent_mcp_service.py tests/test_codeagent_plan_executor.py -q
```

Expected: selected tests PASS when the MCP SDK dependency is installed. If the environment lacks `mcp`, report the environment blocker separately and run unit tests that do not start stdio.

- [ ] **Step 5: Commit Task 5**

```powershell
git add app/services/codeagent_mcp_client.py tests/test_codeagent_mcp_service.py
git commit -m "fix: add MCP backpressure and execution timeout"
```

### Task 6: 仓库工具沙盒与资源预算

**Files:**
- Modify: `app/services/codeagent_mcp_tools.py`
- Modify: `tests/test_codeagent_mcp_tools.py`

**Interfaces:**
- Produces: `_iter_text_files() -> Iterator[Path]`
- Produces: `_compile_literal_pattern(pattern) -> re.Pattern`
- Preserves MCP tool names and result schemas.

- [ ] **Step 1: Write failing sandbox tests**

```python
def test_grep_treats_regex_metacharacters_as_literal(monkeypatch, tmp_path) -> None:
    source = tmp_path / "sample.py"
    source.write_text("value = '(a+)+$'\n", encoding="utf-8")
    monkeypatch.setattr(codeagent_mcp_tools, "REPO_ROOT", tmp_path)
    result = execute_mcp_tool("grep_search_pattern", {"pattern": "(a+)+$"})
    assert result.status == "success"
    assert result.result["match_count"] == 1


def test_grep_skips_oversized_file(monkeypatch, tmp_path) -> None:
    source = tmp_path / "large.py"
    source.write_bytes(b"x" * 128)
    monkeypatch.setattr(codeagent_mcp_tools, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(codeagent_mcp_tools, "MAX_FILE_BYTES", 64)
    result = execute_mcp_tool("grep_search_pattern", {"pattern": "xxx"})
    assert result.result["scanned_files"] == 0
```

```python
def test_grep_rejects_repository_symlink_to_external_file(monkeypatch, tmp_path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("EXTERNAL_SECRET = 'hidden'\n", encoding="utf-8")
    link = repo / "linked.py"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("Symlink creation is unavailable on this Windows environment")
    monkeypatch.setattr(codeagent_mcp_tools, "REPO_ROOT", repo)
    result = execute_mcp_tool("grep_search_pattern", {"pattern": "EXTERNAL_SECRET"})
    assert result.status == "success"
    assert result.result["match_count"] == 0
```

- [ ] **Step 2: Run RED sandbox tests**

Expected: literal-pattern or oversized-file test FAILS against current implementation.

- [ ] **Step 3: Implement streaming safe enumeration**

```python
def _iter_text_files() -> Iterator[Path]:
    yielded = 0
    for candidate in REPO_ROOT.rglob("*"):
        if yielded >= MAX_SCAN_FILES:
            return
        if candidate.is_symlink() or not candidate.is_file():
            continue
        if candidate.suffix.lower() not in TEXT_EXTENSIONS:
            continue
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(REPO_ROOT.resolve(strict=True))
            if resolved.stat().st_size > MAX_FILE_BYTES:
                continue
        except (OSError, ValueError):
            continue
        yielded += 1
        yield resolved


def _compile_literal_pattern(pattern: str) -> re.Pattern[str]:
    if not 2 <= len(pattern) <= MAX_PATTERN_LENGTH:
        raise ValueError("pattern length must be between 2 and 160 characters")
    return re.compile(re.escape(pattern), re.IGNORECASE)
```

Grep and source view must read files line-by-line. Source view stops after `MAX_VIEW_LINES`; neither function may load a whole file into memory.

- [ ] **Step 4: Run GREEN sandbox tests**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' tests/test_codeagent_mcp_tools.py -q
```

Expected: all MCP tool tests PASS.

- [ ] **Step 5: Commit Task 6**

```powershell
git add app/services/codeagent_mcp_tools.py tests/test_codeagent_mcp_tools.py
git commit -m "fix: enforce repository tool sandbox budgets"
```

### Task 7: 创建个人 Skill `explaining-auditing-agent-backends`

**Files:**
- Create: `C:\Users\10039\.codex\skills\explaining-auditing-agent-backends\SKILL.md`
- Create: `C:\Users\10039\.codex\skills\explaining-auditing-agent-backends\agents\openai.yaml`
- Create temporarily for RED/GREEN validation: `.tmp/skill-tests/explaining-auditing-agent-backends-contract.ps1`

**Interfaces:**
- Produces a personal Skill with automatic `explain`, `audit`, and `combined` routing for Agent backend code.

- [ ] **Step 1: Write and run failing Skill contract test**

Write this PowerShell contract test before creating the Skill:

```powershell
$skill = "C:\Users\10039\.codex\skills\explaining-auditing-agent-backends\SKILL.md"
if (-not (Test-Path -LiteralPath $skill)) {
    throw "Skill file does not exist: $skill"
}
$content = Get-Content -Raw -LiteralPath $skill
$required = @(
    "Use when",
    "代码讲解模式",
    "代码审计模式",
    "组合模式",
    "启动时初始化",
    "核心业务链路",
    "依赖关系和核心接口",
    "资源与数据堆积",
    "沙盒与环境隔离",
    "异步工作流与状态机",
    "MCP 工具调用",
    "根本原因分析",
    "错误代码片段",
    "修复方案与代码"
)
foreach ($marker in $required) {
    if (-not $content.Contains($marker)) {
        throw "Missing required marker: $marker"
    }
}
Write-Output "explaining-auditing-agent-backends contract passed"
```

The contract asserts that `SKILL.md` contains:

```text
Use when
代码讲解模式
代码审计模式
组合模式
启动时初始化
核心业务链路
依赖关系和核心接口
资源与数据堆积
沙盒与环境隔离
异步工作流与状态机
MCP 工具调用
根本原因分析
错误代码片段
修复方案与代码
```

Run:

```powershell
powershell -ExecutionPolicy Bypass -File .tmp/skill-tests/explaining-auditing-agent-backends-contract.ps1
```

Expected: FAIL because the Skill does not exist.

- [ ] **Step 2: Initialize the Skill using Skill Creator**

Run the bundled `init_skill.py` with:

```powershell
python C:\Users\10039\.codex\skills\.system\skill-creator\scripts\init_skill.py explaining-auditing-agent-backends --path C:\Users\10039\.codex\skills --interface display_name="Agent 后端代码讲解与审计" --interface short_description="讲解代码链路并审计资源、沙盒、状态机与 MCP 风险" --interface default_prompt="请先判断我要代码讲解、代码审计还是两者，并基于真实代码输出对应结果。"
```

- [ ] **Step 3: Write minimal Skill**

`SKILL.md` must:

- Use only `name` and `description` in YAML frontmatter.
- Start description with `Use when...` and include code explanation and audit trigger keywords.
- Route explanation-only requests to architecture, startup, traces, dependencies, state boundaries and reading order.
- Route audit-only requests to evidence, root cause, severity, bad code, fixed code and verification.
- Route combined requests to explanation first and audit second.
- Require repository evidence and root-cause tracing before fixes.
- Require the four audit dimensions.
- Require the exact per-Bug output contract from the user prompt.
- Include one concise Python Agent backend example.
- Stay under 500 lines and avoid extra README files.

- [ ] **Step 4: Generate and validate agents metadata**

Read `skill-creator/references/openai_yaml.md`, then run `generate_openai_yaml.py` if the initialized metadata does not match the final Skill.

- [ ] **Step 5: Run GREEN contract and quick validation**

```powershell
powershell -ExecutionPolicy Bypass -File .tmp/skill-tests/explaining-auditing-agent-backends-contract.ps1
python C:\Users\10039\.codex\skills\.system\skill-creator\scripts\quick_validate.py C:\Users\10039\.codex\skills\explaining-auditing-agent-backends
```

Expected: both commands exit 0.

- [ ] **Step 6: Remove temporary Skill test artifact**

Delete only `.tmp/skill-tests/explaining-auditing-agent-backends-contract.ps1`; do not create repository documentation for the personal Skill.

### Task 8: Full verification and handoff

**Files:**
- Verify all modified repository files
- Verify personal Skill folder

- [ ] **Step 1: Install declared dependencies if the existing `.venv` is stale**

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

This is required only because the current environment was observed missing the declared `mcp` dependency.

- [ ] **Step 2: Run focused reliability tests**

```powershell
$tmp = (Resolve-Path .tmp\pytest).Path
$env:TEMP=$tmp
$env:TMP=$tmp
.\.venv\Scripts\python.exe -m pytest -o addopts='' --basetemp .tmp\pytest-reliability tests/test_codeagent_worker.py tests/test_codeagent_task_events.py tests/test_codeagent_sse.py tests/test_codeagent_mcp_service.py tests/test_codeagent_mcp_tools.py -q
```

Expected: zero failures.

- [ ] **Step 3: Run full backend suite**

```powershell
.\.venv\Scripts\python.exe -m pytest -o addopts='' --basetemp .tmp\pytest-full -q
```

Expected: zero failures.

- [ ] **Step 4: Run migration smoke tests**

Use a temporary PostgreSQL database when available:

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic downgrade 20260602_0003
.\.venv\Scripts\python.exe -m alembic upgrade head
```

Expected: all commands exit 0. Do not run downgrade against a user or production database.

- [ ] **Step 5: Validate Skill again**

```powershell
python C:\Users\10039\.codex\skills\.system\skill-creator\scripts\quick_validate.py C:\Users\10039\.codex\skills\explaining-auditing-agent-backends
```

Expected: exit 0.

- [ ] **Step 6: Review diff and status**

```powershell
git diff --check
git status --short
```

Confirm only intended reliability files and the pre-existing user changes are present. Do not stage unrelated user changes.

- [ ] **Step 7: Final commit for any verification-only adjustments**

If verification required code changes, stage only those exact paths and commit with a scoped message. Otherwise do not create an empty commit.
