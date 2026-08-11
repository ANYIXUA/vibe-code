from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.api.routes import code_agent as route_module
from app.core.config import Settings
from app.core.runtime import bind_runtime


class _FakeSession:
    def __init__(
        self,
        factory: "_FakeSessionFactory",
        *,
        events: list[SimpleNamespace],
        task_status: str,
    ) -> None:
        self.factory = factory
        self.events = events
        self.task_status = task_status

    def close(self) -> None:
        self.factory.closed_count += 1


class _FakeSessionFactory:
    def __init__(
        self,
        batches: list[list[SimpleNamespace]],
        *,
        statuses: list[str] | None = None,
    ) -> None:
        self._batches = iter(batches)
        self._statuses = iter(statuses or ["running"] * len(batches))
        self.created_count = 0
        self.closed_count = 0

    def __call__(self) -> _FakeSession:
        self.created_count += 1
        return _FakeSession(
            self,
            events=next(self._batches),
            task_status=next(self._statuses),
        )


class _ManualClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


def _event(sequence: int, event: str = "progress") -> SimpleNamespace:
    return SimpleNamespace(
        sequence=sequence,
        event=event,
        stage="workflow",
        message=f"{event}-{sequence}",
        payload={"sequence": sequence, "event": event},
        created_at=datetime(2026, 8, 9, tzinfo=UTC),
    )


def _patch_poll_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        route_module,
        "list_codeagent_task_events",
        lambda db, task_id, owner_username, **kwargs: list(db.events),
    )
    monkeypatch.setattr(
        route_module,
        "get_owned_task",
        lambda db, task_id, owner_username, **kwargs: SimpleNamespace(
            id=task_id,
            status=db.task_status,
        ),
    )


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "app_env": "test",
        "database_url_override": "sqlite:///:memory:",
        "sse_poll_initial_seconds": 0.25,
        "sse_poll_max_seconds": 1.0,
        "sse_poll_multiplier": 2.0,
        "sse_poll_jitter_ratio": 0.0,
    }
    values.update(overrides)
    return Settings(**values)


async def _collect(source) -> list[str]:
    return [item async for item in source]


def test_sse_empty_polls_back_off_and_reset_after_events(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    _patch_poll_queries(monkeypatch)
    factory = _FakeSessionFactory(
        [[], [], [_event(1)], [], [_event(2, "completed")]],
        statuses=["running", "running", "running", "running", "completed"],
    )
    clock = _ManualClock()
    runtime = make_test_runtime(_settings())

    with bind_runtime(runtime):
        emitted = asyncio.run(
            _collect(
                route_module.stream_task_events(
                    task_id="task-1",
                    owner_username="alice",
                    tenant_id="tenant-a",
                    after_sequence=0,
                    max_wait_seconds=10,
                    session_factory=factory,
                    sleep=clock.sleep,
                    clock=clock,
                )
            )
        )

    assert clock.sleeps == [0.25, 0.5, 0.25]
    assert [line.split("\n", 1)[0] for line in emitted] == [
        "event: progress",
        "event: completed",
    ]
    assert factory.created_count == 5
    assert factory.closed_count == factory.created_count


def test_sse_deadline_caps_sleep_and_starts_no_poll_after_expiry(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    _patch_poll_queries(monkeypatch)
    factory = _FakeSessionFactory([[], []])
    clock = _ManualClock()

    with bind_runtime(make_test_runtime(_settings())):
        emitted = asyncio.run(
            _collect(
                route_module.stream_task_events(
                    task_id="task-1",
                    owner_username="alice",
                    tenant_id="tenant-a",
                    after_sequence=0,
                    max_wait_seconds=0.3,
                    session_factory=factory,
                    sleep=clock.sleep,
                    clock=clock,
                )
            )
        )

    assert emitted == []
    assert clock.sleeps == [0.25, pytest.approx(0.05)]
    assert factory.created_count == 2
    assert factory.closed_count == 2


@pytest.mark.parametrize("max_wait_seconds", [0, -1])
def test_sse_non_positive_wait_performs_no_poll_or_sleep(
    max_wait_seconds: int,
    make_test_runtime,
) -> None:
    factory = _FakeSessionFactory([])
    clock = _ManualClock()

    with bind_runtime(make_test_runtime(_settings())):
        emitted = asyncio.run(
            _collect(
                route_module.stream_task_events(
                    task_id="task-1",
                    owner_username="alice",
                    tenant_id="tenant-a",
                    after_sequence=0,
                    max_wait_seconds=max_wait_seconds,
                    session_factory=factory,
                    sleep=clock.sleep,
                    clock=clock,
                )
            )
        )

    assert emitted == []
    assert factory.created_count == 0
    assert clock.sleeps == []


def test_sse_cancellation_propagates_and_closes_the_poll_session(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    _patch_poll_queries(monkeypatch)
    factory = _FakeSessionFactory([[]])

    async def cancelled_sleep(_delay: float) -> None:
        raise asyncio.CancelledError

    async def consume() -> None:
        async for _item in route_module.stream_task_events(
            task_id="task-1",
            owner_username="alice",
            tenant_id="tenant-a",
            after_sequence=0,
            max_wait_seconds=10,
            session_factory=factory,
            sleep=cancelled_sleep,
            clock=lambda: 0.0,
        ):
            pass

    with bind_runtime(make_test_runtime(_settings())):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(consume())

    assert factory.created_count == 1
    assert factory.closed_count == 1


def test_sse_generator_close_starts_no_extra_poll_or_sleep(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    _patch_poll_queries(monkeypatch)
    factory = _FakeSessionFactory([[_event(1)]], statuses=["running"])
    sleeps: list[float] = []

    async def recording_sleep(delay: float) -> None:
        sleeps.append(delay)

    async def consume_one_and_close() -> str:
        source = route_module.stream_task_events(
            task_id="task-1",
            owner_username="alice",
            tenant_id="tenant-a",
            after_sequence=0,
            max_wait_seconds=10,
            session_factory=factory,
            sleep=recording_sleep,
            clock=lambda: 0.0,
        )
        first = await anext(source)
        await source.aclose()
        return first

    with bind_runtime(make_test_runtime(_settings())):
        first = asyncio.run(consume_one_and_close())

    assert first.startswith("event: progress\n")
    assert factory.created_count == 1
    assert factory.closed_count == 1
    assert sleeps == []


def test_sse_query_exception_closes_session_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    factory = _FakeSessionFactory([[]])
    monkeypatch.setattr(
        route_module,
        "list_codeagent_task_events",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("query failed")),
    )

    with bind_runtime(make_test_runtime(_settings())):
        with pytest.raises(RuntimeError, match="query failed"):
            asyncio.run(
                _collect(
                    route_module.stream_task_events(
                        task_id="task-1",
                        owner_username="alice",
                        tenant_id="tenant-a",
                        after_sequence=0,
                        max_wait_seconds=10,
                        session_factory=factory,
                        sleep=asyncio.sleep,
                        clock=lambda: 0.0,
                    )
                )
            )

    assert factory.created_count == 1
    assert factory.closed_count == 1


def test_stream_endpoint_releases_authorization_session_before_streaming(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    _patch_poll_queries(monkeypatch)
    factory = _FakeSessionFactory(
        [[], [_event(1, "completed")]],
        statuses=["running", "completed"],
    )
    runtime = replace(
        make_test_runtime(_settings()),
        session_factory=factory,
    )

    with bind_runtime(runtime):
        response = route_module.stream_codeagent_task_events_for_task(
            "task-1",
            after_sequence=0,
            max_wait_seconds=10,
            current_user={
                "username": "alice",
                "role": "user",
                "tenant_id": "tenant-a",
                "permission_tags": ("public",),
            },
        )
        assert factory.created_count == 1
        assert factory.closed_count == 1
        emitted = asyncio.run(_collect(response.body_iterator))

    assert emitted[0].startswith("event: completed\n")
    assert factory.created_count == 2
    assert factory.closed_count == 2


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"sse_poll_initial_seconds": float("inf")}, "finite number"),
        ({"sse_poll_max_seconds": 0}, "greater than 0"),
        ({"sse_poll_multiplier": 0.5}, "greater than or equal to 1"),
        ({"sse_poll_jitter_ratio": 1.1}, "less than or equal to 1"),
        (
            {"sse_poll_initial_seconds": 2, "sse_poll_max_seconds": 1},
            "SSE_POLL_MAX_SECONDS",
        ),
    ],
)
def test_sse_backoff_settings_reject_invalid_values(
    overrides: dict[str, object],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _settings(**overrides)
