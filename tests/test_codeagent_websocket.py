from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

from app.api.routes import code_agent as route_module
from app.core.config import Settings
from app.core.runtime import RuntimeResources, bind_runtime
from app.db.base import Base
from app.main import create_app
from app.services.persistence import create_codeagent_task, create_codeagent_task_event, create_session
from app.services.users import create_user_account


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
        self.last_status = "running"

    def __call__(self) -> _FakeSession:
        self.created_count += 1
        self.last_status = next(self._statuses, self.last_status)
        return _FakeSession(
            self,
            events=next(self._batches, []),
            task_status=self.last_status,
        )


class _RecordingWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []
        self.close_codes: list[int] = []

    async def send_json(self, message: dict[str, object]) -> None:
        self.messages.append(message)

    async def close(self, code: int) -> None:
        self.close_codes.append(code)


class _FakeRedis:
    def close(self) -> None:
        pass


@pytest.fixture
def websocket_api_app():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url_override="sqlite:///:memory:",
        jwt_secret_key="test-websocket-jwt-secret-" + "j" * 32,
        alert_webhook_token="test-websocket-alert-token-" + "a" * 32,
        codeagent_confirmation_secret="test-websocket-confirmation-secret-" + "c" * 32,
        readonly_database_url="",
        redis_host="test-redis.invalid",
        model_provider="",
        model_api_key="",
        model_base_url="",
        qwen_api_key="",
        qwen_base_url="",
        rag_node_enabled=False,
        rag_node_base_url="",
    )
    runtime = RuntimeResources(
        settings=settings,
        engine=engine,
        session_factory=sessionmaker(bind=engine, autoflush=False, autocommit=False),
        redis_client=_FakeRedis(),
        model_gateway=object(),
        readonly_engine=None,
    )
    Base.metadata.create_all(bind=engine)
    db = runtime.session_factory()
    try:
        create_user_account(db, "alice", "test-login-password", role="user")
        session = create_session(db, "alice", tenant_id="default")
        task = create_codeagent_task(
            db,
            session_id=session.id,
            requested_by="alice",
            topic="completed websocket task",
            tenant_id="default",
        )
        create_codeagent_task_event(
            db,
            task,
            {
                "sequence": 2,
                "event": "completed",
                "stage": "finalizer",
                "message": "done",
                "result": {"status": "completed"},
            },
        )
        task.status = "completed"
        db.commit()
        task_id = task.id
    finally:
        db.close()
    app = create_app(resources=runtime)
    app.state.websocket_test_task_id = task_id
    yield app
    engine.dispose()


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
        "websocket_poll_initial_seconds": 0.25,
        "websocket_poll_max_seconds": 1.0,
        "websocket_poll_multiplier": 2.0,
        "websocket_poll_jitter_ratio": 0.0,
    }
    values.update(overrides)
    return Settings(**values)


def test_websocket_replays_after_sequence_and_closes_after_terminal(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    observed_after_sequences: list[int] = []
    factory = _FakeSessionFactory(
        [[_event(6), _event(7, "completed")]],
        statuses=["completed"],
    )
    monkeypatch.setattr(
        route_module,
        "list_codeagent_task_events",
        lambda db, task_id, owner_username, **kwargs: (
            observed_after_sequences.append(kwargs["after_sequence"]) or list(db.events)
        ),
    )
    monkeypatch.setattr(
        route_module,
        "get_owned_task",
        lambda db, task_id, owner_username, **kwargs: SimpleNamespace(
            id=task_id,
            status=db.task_status,
        ),
    )
    websocket = _RecordingWebSocket()

    with bind_runtime(make_test_runtime(_settings())):
        asyncio.run(
            route_module.stream_task_events_over_websocket(
                websocket=websocket,  # type: ignore[arg-type]
                task_id="task-1",
                owner_username="alice",
                tenant_id="tenant-a",
                after_sequence=5,
                session_factory=factory,
            )
        )

    assert observed_after_sequences == [5, 7]
    assert [message["type"] for message in websocket.messages] == [
        "task_event",
        "task_event",
        "stream_end",
    ]
    assert [message.get("sequence") for message in websocket.messages[:2]] == [6, 7]
    assert websocket.messages[-1]["last_sequence"] == 7
    assert websocket.close_codes == [1000]
    assert factory.closed_count == factory.created_count == 2


def test_websocket_empty_polls_back_off_and_reset_after_events(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    _patch_poll_queries(monkeypatch)
    factory = _FakeSessionFactory(
        [[], [], [_event(1)], [], [_event(2, "completed")]],
        statuses=["running", "running", "running", "running", "completed"],
    )
    websocket = _RecordingWebSocket()
    delays: list[float] = []

    async def record_wait(_websocket, delay: float) -> bool:
        delays.append(delay)
        return True

    with bind_runtime(make_test_runtime(_settings())):
        asyncio.run(
            route_module.stream_task_events_over_websocket(
                websocket=websocket,  # type: ignore[arg-type]
                task_id="task-1",
                owner_username="alice",
                tenant_id="tenant-a",
                after_sequence=0,
                session_factory=factory,
                wait_for_activity=record_wait,
            )
        )

    assert delays == [0.25, 0.5, 0.25]
    assert [message.get("event", {}).get("event") for message in websocket.messages[:-1]] == [
        "progress",
        "completed",
    ]
    assert factory.closed_count == factory.created_count == 6


def test_websocket_terminal_task_replays_every_page_before_stream_end(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    _patch_poll_queries(monkeypatch)
    factory = _FakeSessionFactory(
        [[_event(1)], [_event(2, "completed")]],
        statuses=["completed", "completed"],
    )
    websocket = _RecordingWebSocket()

    with bind_runtime(make_test_runtime(_settings())):
        asyncio.run(
            route_module.stream_task_events_over_websocket(
                websocket=websocket,  # type: ignore[arg-type]
                task_id="task-1",
                owner_username="alice",
                tenant_id="tenant-a",
                after_sequence=0,
                session_factory=factory,
            )
        )

    assert [message.get("sequence") for message in websocket.messages[:-1]] == [1, 2]
    assert websocket.messages[-1]["type"] == "stream_end"
    assert factory.closed_count == factory.created_count == 3


def test_websocket_disconnect_stops_without_extra_poll(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    _patch_poll_queries(monkeypatch)
    factory = _FakeSessionFactory([[]])
    websocket = _RecordingWebSocket()

    async def disconnect(_websocket, _delay: float) -> bool:
        return False

    with bind_runtime(make_test_runtime(_settings())):
        asyncio.run(
            route_module.stream_task_events_over_websocket(
                websocket=websocket,  # type: ignore[arg-type]
                task_id="task-1",
                owner_username="alice",
                tenant_id="tenant-a",
                after_sequence=0,
                session_factory=factory,
                wait_for_activity=disconnect,
            )
        )

    assert websocket.messages == []
    assert websocket.close_codes == []
    assert factory.closed_count == factory.created_count == 1


def test_websocket_query_exception_sends_safe_error_and_closes_1011(
    monkeypatch: pytest.MonkeyPatch,
    make_test_runtime,
) -> None:
    factory = _FakeSessionFactory([[]])
    websocket = _RecordingWebSocket()
    monkeypatch.setattr(
        route_module,
        "list_codeagent_task_events",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("query failed")),
    )

    with bind_runtime(make_test_runtime(_settings())):
        asyncio.run(
            route_module.stream_task_events_over_websocket(
                websocket=websocket,  # type: ignore[arg-type]
                task_id="task-1",
                owner_username="alice",
                tenant_id="tenant-a",
                after_sequence=0,
                session_factory=factory,
            )
        )

    assert factory.closed_count == factory.created_count == 1
    assert websocket.messages == [
        {
            "type": "error",
            "error": {
                "code": "INTERNAL_ERROR",
                "message": "The task event stream failed.",
            },
        }
    ]
    assert websocket.close_codes == [1011]


def test_websocket_requires_first_frame_authentication(websocket_api_app) -> None:
    with TestClient(websocket_api_app) as client:
        with client.websocket_connect(
            "/api/v1/code-agent/tasks/missing/events/ws"
        ) as websocket:
            websocket.send_json({"type": "ping"})
            assert websocket.receive_json() == {
                "type": "error",
                "error": {
                    "code": "AUTH_UNAUTHORIZED",
                    "message": "WebSocket authentication is required.",
                },
            }
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_json()
            assert closed.value.code == 4401


def test_websocket_authenticates_replays_and_ends(websocket_api_app) -> None:
    with TestClient(websocket_api_app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "alice", "password": "test-login-password"},
        )
        token = login.json()["access_token"]
        task_id = websocket_api_app.state.websocket_test_task_id

        with client.websocket_connect(
            f"/api/v1/code-agent/tasks/{task_id}/events/ws?after_sequence=0"
        ) as websocket:
            websocket.send_json({"type": "authenticate", "token": token})
            assert websocket.receive_json() == {
                "type": "ready",
                "task_id": task_id,
                "after_sequence": 0,
            }
            event = websocket.receive_json()
            assert event["type"] == "task_event"
            assert event["sequence"] == 1
            assert event["event"]["event"] == "task_created"
            event = websocket.receive_json()
            assert event["type"] == "task_event"
            assert event["sequence"] == 2
            assert event["event"]["event"] == "completed"
            assert websocket.receive_json() == {
                "type": "stream_end",
                "task_id": task_id,
                "last_sequence": 2,
                "task_status": "completed",
            }
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_json()
            assert closed.value.code == 1000


def test_websocket_hides_missing_or_unowned_task_after_authentication(
    websocket_api_app,
) -> None:
    with TestClient(websocket_api_app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "alice", "password": "test-login-password"},
        )
        token = login.json()["access_token"]

        with client.websocket_connect(
            "/api/v1/code-agent/tasks/not-visible/events/ws"
        ) as websocket:
            websocket.send_json({"type": "authenticate", "token": token})
            assert websocket.receive_json() == {
                "type": "error",
                "error": {
                    "code": "TASK_NOT_FOUND",
                    "message": "Task not found.",
                },
            }
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_json()
            assert closed.value.code == 4404


def test_websocket_handshake_authorization_runs_off_event_loop(
    websocket_api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    authorization_threads: list[int] = []
    stream_threads: list[int] = []

    def record_authentication(_db, _token: str) -> dict[str, object]:
        authorization_threads.append(threading.get_ident())
        return {"username": "alice", "tenant_id": "default"}

    monkeypatch.setattr(route_module, "authenticate_access_token", record_authentication)
    monkeypatch.setattr(
        route_module,
        "get_owned_task",
        lambda _db, task_id, _owner, **_kwargs: SimpleNamespace(id=task_id, status="completed"),
    )

    async def record_stream_thread(*, websocket, task_id: str, **_kwargs) -> None:
        stream_threads.append(threading.get_ident())
        await websocket.send_json(
            {"type": "stream_end", "task_id": task_id, "last_sequence": 0}
        )
        await websocket.close(code=1000)

    monkeypatch.setattr(route_module, "stream_task_events_over_websocket", record_stream_thread)

    with TestClient(websocket_api_app) as client:
        task_id = websocket_api_app.state.websocket_test_task_id
        with client.websocket_connect(
            f"/api/v1/code-agent/tasks/{task_id}/events/ws"
        ) as websocket:
            websocket.send_json({"type": "authenticate", "token": "test-token"})
            assert websocket.receive_json()["type"] == "ready"
            assert websocket.receive_json()["type"] == "stream_end"

    assert len(authorization_threads) == len(stream_threads) == 1
    assert authorization_threads[0] != stream_threads[0]


def test_websocket_unexpected_handshake_failure_sends_safe_error_and_closes_1011(
    websocket_api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        route_module,
        "authenticate_access_token",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("database secret")),
    )

    with TestClient(websocket_api_app) as client:
        task_id = websocket_api_app.state.websocket_test_task_id
        with client.websocket_connect(
            f"/api/v1/code-agent/tasks/{task_id}/events/ws"
        ) as websocket:
            websocket.send_json({"type": "authenticate", "token": "test-token"})
            assert websocket.receive_json() == {
                "type": "error",
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "The task event stream failed.",
                },
            }
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_json()
            assert closed.value.code == 1011


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"websocket_poll_initial_seconds": float("inf")}, "finite number"),
        ({"websocket_poll_max_seconds": 0}, "greater than 0"),
        ({"websocket_poll_multiplier": 0.5}, "greater than or equal to 1"),
        ({"websocket_poll_jitter_ratio": 1.1}, "less than or equal to 1"),
        (
            {"websocket_poll_initial_seconds": 2, "websocket_poll_max_seconds": 1},
            "WEBSOCKET_POLL_MAX_SECONDS",
        ),
    ],
)
def test_websocket_backoff_settings_reject_invalid_values(
    overrides: dict[str, object],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _settings(**overrides)


def test_legacy_sse_environment_names_remain_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SSE_POLL_INITIAL_SECONDS", "0.75")
    monkeypatch.setenv("SSE_POLL_MAX_SECONDS", "3")

    settings = Settings(_env_file=None, app_env="test", database_url_override="sqlite:///:memory:")

    assert settings.websocket_poll_initial_seconds == 0.75
    assert settings.websocket_poll_max_seconds == 3.0


def test_websocket_environment_names_take_precedence_over_legacy_sse_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WEBSOCKET_POLL_INITIAL_SECONDS", "0.5")
    monkeypatch.setenv("SSE_POLL_INITIAL_SECONDS", "9")
    monkeypatch.setenv("WEBSOCKET_POLL_MAX_SECONDS", "2")
    monkeypatch.setenv("SSE_POLL_MAX_SECONDS", "10")

    settings = Settings(_env_file=None, app_env="test", database_url_override="sqlite:///:memory:")

    assert settings.websocket_poll_initial_seconds == 0.5
    assert settings.websocket_poll_max_seconds == 2.0
