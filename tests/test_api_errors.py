from __future__ import annotations

import json
import logging
from io import StringIO
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.core.logging import JsonFormatter, log_exception
from app.core.runtime import RuntimeResources
from app.db.base import Base
from app.db.models import CodeAgentTask
from app.main import create_app
from app.services.users import create_user_account


class _FakeRedis:
    def close(self) -> None:
        pass


@pytest.fixture
def api_app():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url_override="sqlite:///:memory:",
        jwt_secret_key="test-api-jwt-secret-" + "j" * 32,
        alert_webhook_token="test-api-alert-token-" + "a" * 32,
        codeagent_confirmation_secret="test-api-confirmation-secret-" + "c" * 32,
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
    Base.metadata.create_all(bind=runtime.engine)
    db = runtime.session_factory()
    try:
        create_user_account(db, "alice", "test-login-password", role="user")
    finally:
        db.close()
    app = create_app(resources=runtime)

    @app.get("/test/api-error")
    def raises_api_error():
        from app.core.errors import ApiError, ErrorCode

        raise ApiError(409, ErrorCode.TASK_STATE_CONFLICT, "Task state conflict.")

    @app.get("/test/legacy-error")
    def raises_legacy_error():
        raise HTTPException(status_code=418, detail="legacy-secret-detail")

    @app.get("/test/unhandled-error")
    def raises_unhandled_error():
        raise RuntimeError("database-password")

    @app.get("/test/dependency-error")
    def raises_dependency_error():
        raise SQLAlchemyError("postgresql://user:database-password@db/app")

    yield app
    engine.dispose()


@pytest.fixture
def client(api_app):
    with TestClient(api_app, raise_server_exceptions=False) as active_client:
        yield active_client


def _assert_canonical_error(response, *, code: str, status_code: int) -> dict[str, object]:
    assert response.status_code == status_code
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == code
    assert body["error"]["trace_id"] == response.headers["X-Trace-ID"]
    assert "detail" not in body
    return body["error"]


def test_validation_error_uses_only_the_canonical_error_envelope(client: TestClient) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": 9, "password": {"secret": "request-password"}},
        headers={"X-Trace-ID": "trace-validation"},
    )

    error = _assert_canonical_error(response, code="VALIDATION_ERROR", status_code=422)
    assert error["trace_id"] == "trace-validation"
    assert error["details"]
    assert "request-password" not in response.text


def test_api_error_and_legacy_http_exception_use_safe_stable_codes(client: TestClient) -> None:
    api_response = client.get("/test/api-error")
    legacy_response = client.get("/test/legacy-error")

    api_error = _assert_canonical_error(
        api_response,
        code="TASK_STATE_CONFLICT",
        status_code=409,
    )
    legacy_error = _assert_canonical_error(
        legacy_response,
        code="HTTP_ERROR",
        status_code=418,
    )
    assert api_error["message"] == "Task state conflict."
    assert legacy_error["message"] == "Request failed."
    assert "legacy-secret-detail" not in legacy_response.text


def test_authentication_and_not_found_errors_use_canonical_envelope(client: TestClient) -> None:
    unauthorized = client.get("/api/v1/auth/me")
    not_found = client.get("/api/v1/does-not-exist")

    _assert_canonical_error(unauthorized, code="AUTH_UNAUTHORIZED", status_code=401)
    _assert_canonical_error(not_found, code="NOT_FOUND", status_code=404)
    assert unauthorized.headers["WWW-Authenticate"] == "Bearer"


def test_invalid_credentials_use_auth_error_without_leaking_input(client: TestClient) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "nobody", "password": "login-password"},
    )

    error = _assert_canonical_error(
        response,
        code="AUTH_INVALID_CREDENTIALS",
        status_code=401,
    )
    assert error["message"] == "Invalid credentials."
    assert "login-password" not in response.text


def test_task_missing_and_rbac_denial_keep_specific_codes(client: TestClient) -> None:
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "alice", "password": "test-login-password"},
    )
    token = login.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    missing = client.get("/api/v1/code-agent/tasks/missing-task", headers=headers)
    forbidden = client.post(
        "/api/v1/code-agent/tools/readonly-sql/execute",
        headers=headers,
        json={"sql": "select 1", "human_confirmed": False},
    )

    _assert_canonical_error(missing, code="TASK_NOT_FOUND", status_code=404)
    _assert_canonical_error(forbidden, code="AUTH_FORBIDDEN", status_code=403)


def test_unhandled_exception_is_generic_and_logged_without_secret(
    caplog: pytest.LogCaptureFixture,
    client: TestClient,
) -> None:
    with caplog.at_level(logging.INFO):
        response = client.get(
            "/test/unhandled-error",
            headers={"X-Trace-ID": "trace-unhandled"},
        )

    error = _assert_canonical_error(response, code="INTERNAL_ERROR", status_code=500)
    assert error["message"] == "An internal error occurred."
    assert "database-password" not in response.text
    assert "database-password" not in caplog.text
    assert "trace-unhandled" in caplog.text
    exception_record = next(
        record for record in caplog.records if getattr(record, "event", "") == "api_unhandled_error"
    )
    request_record = next(
        record
        for record in caplog.records
        if record.name == "app.core.observability" and getattr(record, "status_code", None) == 500
    )
    assert error["trace_id"] == exception_record.trace_id == request_record.trace_id


def test_generated_trace_id_is_shared_by_request_log_exception_log_body_and_header(
    caplog: pytest.LogCaptureFixture,
    client: TestClient,
) -> None:
    with caplog.at_level(logging.INFO):
        response = client.get("/test/unhandled-error")

    trace_id = response.json()["error"]["trace_id"]
    exception_record = next(
        record for record in caplog.records if getattr(record, "event", "") == "api_unhandled_error"
    )
    request_record = next(
        record
        for record in caplog.records
        if record.name == "app.core.observability" and getattr(record, "status_code", None) == 500
    )
    assert trace_id == response.headers["X-Trace-ID"]
    assert trace_id == exception_record.trace_id
    assert trace_id == request_record.trace_id


def test_redis_enqueue_failure_preserves_queued_task_and_durable_intent(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
) -> None:
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "alice", "password": "test-login-password"},
    )
    token = login.json()["access_token"]
    monkeypatch.setattr(
        "app.api.routes.code_agent.enqueue_codeagent_task",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RedisConnectionError("redis-password")),
    )

    response = client.post(
        "/api/v1/code-agent/tasks",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": "exercise redis dependency classification", "agent": "general"},
    )

    assert response.status_code == 200
    assert response.json()["task"]["status"] == "queued"
    assert "redis-password" not in response.text
    db = client.app.state.runtime.session_factory()
    try:
        task = db.query(CodeAgentTask).filter_by(
            topic="exercise redis dependency classification"
        ).one()
        assert task.status == "queued"
        assert task.last_error is None
        from app.db.models import CodeAgentTaskDispatchOutbox
        intent = db.query(CodeAgentTaskDispatchOutbox).filter_by(task_id=task.id).one()
        assert intent.status == "pending"
        assert intent.last_error == "redis_delivery_failed"
    finally:
        db.close()


def test_classified_dependency_error_is_503_and_redacted(
    caplog: pytest.LogCaptureFixture,
    client: TestClient,
) -> None:
    with caplog.at_level(logging.ERROR):
        response = client.get(
            "/test/dependency-error",
            headers={"X-Trace-ID": "trace-dependency"},
        )

    _assert_canonical_error(
        response,
        code="DEPENDENCY_UNAVAILABLE",
        status_code=503,
    )
    assert "database-password" not in response.text
    assert "database-password" not in caplog.text
    assert "trace-dependency" in caplog.text


def test_json_formatter_and_log_exception_recursively_redact_sensitive_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger("tests.api-errors")
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    try:
        with caplog.at_level(logging.ERROR, logger="tests.api-errors"):
            log_exception(
                logger,
                event="api_dependency_error",
                component="api",
                error_code="DEPENDENCY_UNAVAILABLE",
                exception=RuntimeError("raw-exception-secret"),
                safe_fields={
                    "task_id": "task-1",
                    "metadata": {
                        "password": "nested-password",
                        "database_url": "postgresql://user:db-password@db/app",
                        "operation": "read",
                    },
                    "not_allowed": "must-not-be-emitted",
                },
            )
        record = caplog.records[-1]
        rendered = json.loads(handler.format(record))
    finally:
        logger.removeHandler(handler)

    serialized = json.dumps(rendered)
    assert rendered["event"] == "api_dependency_error"
    assert rendered["component"] == "api"
    assert rendered["exception_type"] == "RuntimeError"
    assert rendered["task_id"] == "task-1"
    assert rendered["metadata"]["password"] == "[REDACTED]"
    assert rendered["metadata"]["database_url"] == "[REDACTED]"
    assert "nested-password" not in serialized
    assert "db-password" not in serialized
    assert "raw-exception-secret" not in serialized
    assert "must-not-be-emitted" not in serialized


def test_json_formatter_redacts_secrets_embedded_in_message_query_and_path() -> None:
    password_value = "value-" + "p" * 24
    access_value = "value-" + "a" * 24
    refresh_value = "value-" + "r" * 24
    jwt_value = ".".join(
        (
            "eyJhbGciOiJIUzI1NiJ9",
            "eyJzdWIiOiJhbGljZSJ9",
            "signaturevalue",
        )
    )
    message = (
        json.dumps(
            {
                "password": password_value,
                "access_token": access_value,
                "refresh_token": refresh_value,
            }
        )
        + f" callback?refresh_token={refresh_value}"
        + f" Authorization: Bearer {access_value}"
        + f" dsn=postgresql://user:{password_value}@db/app"
        + f" compact={jwt_value}"
    )
    output = StringIO()
    logger = logging.getLogger("tests.api-errors.formatted")
    logger.propagate = False
    logger.setLevel(logging.ERROR)
    handler = logging.StreamHandler(output)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    try:
        logger.error(
            message,
            extra={"path": f"/callback/{jwt_value}?refresh_token={refresh_value}"},
        )
    finally:
        logger.removeHandler(handler)
        logger.propagate = True

    rendered = output.getvalue()
    for sensitive_value in (password_value, access_value, refresh_value, jwt_value):
        assert sensitive_value not in rendered
    assert rendered.count("[REDACTED]") >= 6


def test_json_formatter_redacts_escaped_quotes_in_quoted_secret_values() -> None:
    leak_markers = tuple(f"escaped_tail_{index}_" + "x" * 12 for index in range(5))
    secret_values = (
        'prefix"' + leak_markers[0],
        'access\\"' + leak_markers[1],
        'refresh\\\\"' + leak_markers[2],
        'token"middle"' + leak_markers[3],
    )
    message = (
        json.dumps(
            {
                "password": secret_values[0],
                "access_token": secret_values[1],
                "refresh_token": secret_values[2],
                "token": secret_values[3],
            }
        )
        + f" 'secret': 'single\\'{leak_markers[4]}'"
    )
    output = StringIO()
    logger = logging.getLogger("tests.api-errors.escaped-formatted")
    logger.propagate = False
    logger.setLevel(logging.ERROR)
    handler = logging.StreamHandler(output)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    try:
        logger.error(message)
    finally:
        logger.removeHandler(handler)
        logger.propagate = True

    rendered = output.getvalue()
    parsed = json.loads(rendered)
    if any(marker in parsed["message"] for marker in leak_markers):
        pytest.fail("formatted log contained an unredacted escaped secret")
    assert parsed["message"].count("[REDACTED]") == len(leak_markers)


def test_json_formatter_redacts_escape_aware_named_and_mixed_quote_assignments() -> None:
    leak_markers = tuple(f"named_tail_{index}_" + "y" * 12 for index in range(4))
    message = " ".join(
        (
            f'password="prefix\\\"{leak_markers[0]}"',
            f"token='prefix\\'{leak_markers[1]}'",
            f'"password": \'prefix\\\\\\\'{leak_markers[2]}\'',
            f"'token': \"prefix\\\\\\\"{leak_markers[3]}\"",
        )
    )
    json_markers = tuple(f"json_tail_{index}_" + "z" * 12 for index in range(2))
    json_message = json.dumps(
        {
            "password": 'prefix"' + json_markers[0],
            "refresh_token": 'prefix\\\\"' + json_markers[1],
        }
    )
    output = StringIO()
    logger = logging.getLogger("tests.api-errors.named-escaped-formatted")
    logger.propagate = False
    logger.setLevel(logging.ERROR)
    handler = logging.StreamHandler(output)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    try:
        logger.error(json_message)
        logger.error(message)
    finally:
        logger.removeHandler(handler)
        logger.propagate = True

    rendered = output.getvalue()
    if any(marker in rendered for marker in (*leak_markers, *json_markers)):
        pytest.fail("formatted log contained an unredacted named secret")
    records = [json.loads(line) for line in rendered.splitlines()]
    assert json.loads(records[0]["message"]) == {
        "password": "[REDACTED]",
        "refresh_token": "[REDACTED]",
    }
    assert records[1]["message"].count("[REDACTED]") == len(leak_markers)


def test_console_fetch_helper_reads_only_canonical_errors_and_has_generic_fallback() -> None:
    source = Path("frontend/console/src/App.jsx").read_text(encoding="utf-8")
    error_source = Path("frontend/console/src/apiErrors.js").read_text(encoding="utf-8")

    request_block = source.split("async function request", 1)[1].split(
        "async function checkHealth",
        1,
    )[0]
    assert "responseError(body, response.status)" in request_block
    assert "canonicalErrorBody" in error_source
    assert "Request failed with status" in error_source
    assert "body.detail" not in request_block
    assert "JSON.parse(text)" not in request_block


def test_console_websocket_error_frame_uses_the_strict_canonical_error_validator() -> None:
    error_source = Path("frontend/console/src/apiErrors.js").read_text(encoding="utf-8")
    stream_source = Path("frontend/console/src/websocketTaskStream.js").read_text(encoding="utf-8")

    assert "canonicalErrorBody(body)" in error_source
    assert "errorBody?.error?.message" in error_source
    assert "responseError(" in stream_source
    assert "{ error: message.error }" in stream_source
