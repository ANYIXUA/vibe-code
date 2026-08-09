from __future__ import annotations

import json
import logging
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services import policy_availability as policy_availability_module
from app.api.dependencies.auth import get_current_user
from app.main import create_app
from app.services.policy_availability import (
    PolicyUnavailableError,
    clear_policy_availability_state,
    load_policy_file,
    policy_readiness_snapshot,
)


@pytest.fixture(autouse=True)
def _reset_policy_availability() -> None:
    clear_policy_availability_state()
    yield
    clear_policy_availability_state()


def _json_object(text: str) -> dict[str, object]:
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("policy root must be an object")
    return value


def test_missing_policy_warns_once_and_is_reported_unavailable(
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing.json"

    with caplog.at_level(logging.WARNING):
        with pytest.raises(PolicyUnavailableError) as first:
            load_policy_file("sql_tool", missing, _json_object)
        with pytest.raises(PolicyUnavailableError):
            load_policy_file("sql_tool", missing, _json_object)

    warnings = [
        record
        for record in caplog.records
        if getattr(record, "event", "") == "policy_file_missing"
    ]
    assert len(warnings) == 1
    assert first.value.policy_name == "sql_tool"
    assert first.value.reason == "missing"
    assert "missing.json" not in caplog.text
    assert policy_readiness_snapshot() == {
        "ready": False,
        "policies": {"sql_tool": {"status": "unavailable", "reason": "missing"}},
    }


def test_changed_policy_fingerprint_reloads_and_warning_state_recovers(
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "policy.json"
    policy_path.write_text('{"version": 1}', encoding="utf-8")

    first = load_policy_file("opencode", policy_path, _json_object)
    policy_path.write_text("{not-json", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        with pytest.raises(PolicyUnavailableError):
            load_policy_file("opencode", policy_path, _json_object)
        with pytest.raises(PolicyUnavailableError):
            load_policy_file("opencode", policy_path, _json_object)
    policy_path.write_text('{"version": 2}', encoding="utf-8")
    recovered = load_policy_file("opencode", policy_path, _json_object)
    policy_path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(PolicyUnavailableError):
        load_policy_file("opencode", policy_path, _json_object)

    warnings = [
        record
        for record in caplog.records
        if getattr(record, "event", "") == "policy_file_invalid"
    ]
    assert first == {"version": 1}
    assert recovered == {"version": 2}
    assert len(warnings) == 2
    assert policy_readiness_snapshot()["ready"] is False


def test_loader_does_not_reuse_a_cached_value_after_file_is_deleted(tmp_path: Path) -> None:
    policy_path = tmp_path / "policy.json"
    policy_path.write_text('{"enabled": true}', encoding="utf-8")
    assert load_policy_file("rbac", policy_path, _json_object) == {"enabled": True}

    policy_path.unlink()

    with pytest.raises(PolicyUnavailableError):
        load_policy_file("rbac", policy_path, _json_object)


def test_policy_unavailable_maps_to_canonical_http_503(
    make_test_runtime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = make_test_runtime()
    app = create_app(resources=runtime)
    app.dependency_overrides[get_current_user] = lambda: {
        "username": "alice",
        "role": "developer",
        "tenant_id": "tenant-a",
        "permission_tags": ["public"],
    }
    monkeypatch.setattr(
        "app.api.routes.code_agent.load_opencode_project_config",
        lambda: (_ for _ in ()).throw(
            PolicyUnavailableError("opencode", Path("private-agent-policy.json"), "missing")
        ),
    )

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/v1/code-agent/agents")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "POLICY_UNAVAILABLE"
    assert "private-agent-policy.json" not in response.text
    assert "detail" not in response.json()


def test_health_stays_live_while_readiness_reports_unavailable_controls(
    make_test_runtime,
    tmp_path: Path,
) -> None:
    base_runtime = make_test_runtime()
    settings = base_runtime.settings.model_copy(
        update={
            "rbac_policy_path": str(tmp_path / "missing-rbac.json"),
            "sql_tool_policy_path": str(tmp_path / "missing-sql.json"),
        }
    )
    runtime = replace(base_runtime, settings=settings)
    app = create_app(resources=runtime)

    with TestClient(app, raise_server_exceptions=False) as client:
        health = client.get("/api/v1/health")
        readiness = client.get("/api/v1/ready")

    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["policies"]["ready"] is False
    assert readiness.status_code == 503
    assert readiness.json()["error"]["code"] == "POLICY_UNAVAILABLE"


def test_older_slow_success_cannot_overwrite_newer_invalid_policy_state(
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "racing-policy.json"
    policy_path.write_text('{"version": 1}', encoding="utf-8")
    parser_started = threading.Event()
    release_old_parser = threading.Event()
    old_results: list[dict[str, object]] = []
    old_errors: list[BaseException] = []
    new_results: list[dict[str, object]] = []
    new_errors: list[BaseException] = []
    new_loader_started = threading.Event()

    def blocking_parser(text: str) -> dict[str, object]:
        value = _json_object(text)
        if value == {"version": 1}:
            parser_started.set()
            assert release_old_parser.wait(timeout=5)
        return value

    def load_old_policy() -> None:
        try:
            old_results.append(load_policy_file("rbac", policy_path, blocking_parser))
        except BaseException as exc:
            old_errors.append(exc)

    def load_new_policy() -> None:
        new_loader_started.set()
        try:
            new_results.append(load_policy_file("rbac", policy_path, blocking_parser))
        except BaseException as exc:
            new_errors.append(exc)

    old_thread = threading.Thread(target=load_old_policy)
    old_thread.start()
    assert parser_started.wait(timeout=5)
    policy_path.write_text("{invalid-json", encoding="utf-8")
    new_thread = threading.Thread(target=load_new_policy)
    new_thread.start()
    assert new_loader_started.wait(timeout=5)
    release_old_parser.set()
    old_thread.join(timeout=5)
    new_thread.join(timeout=5)

    assert old_thread.is_alive() is False
    assert new_thread.is_alive() is False
    assert old_results == []
    assert len(old_errors) == 1
    assert isinstance(old_errors[0], PolicyUnavailableError)
    assert new_results == []
    assert len(new_errors) == 1
    assert isinstance(new_errors[0], PolicyUnavailableError)
    assert policy_readiness_snapshot()["policies"]["rbac"] == {
        "status": "unavailable",
        "reason": "invalid",
    }


def test_older_slow_failure_cannot_overwrite_newer_recovered_policy(
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "recovering-policy.json"
    policy_path.write_text("invalid-v1", encoding="utf-8")
    parser_started = threading.Event()
    release_old_parser = threading.Event()
    old_results: list[dict[str, object]] = []
    old_errors: list[BaseException] = []
    new_results: list[dict[str, object]] = []
    new_errors: list[BaseException] = []
    new_loader_started = threading.Event()

    def blocking_parser(text: str) -> dict[str, object]:
        if text == "invalid-v1":
            parser_started.set()
            assert release_old_parser.wait(timeout=5)
            raise ValueError("invalid policy")
        return _json_object(text)

    def load_old_policy() -> None:
        try:
            old_results.append(load_policy_file("sql_tool", policy_path, blocking_parser))
        except BaseException as exc:
            old_errors.append(exc)

    def load_new_policy() -> None:
        new_loader_started.set()
        try:
            new_results.append(load_policy_file("sql_tool", policy_path, blocking_parser))
        except BaseException as exc:
            new_errors.append(exc)

    old_thread = threading.Thread(target=load_old_policy)
    old_thread.start()
    assert parser_started.wait(timeout=5)
    policy_path.write_text('{"version": 2}', encoding="utf-8")
    new_thread = threading.Thread(target=load_new_policy)
    new_thread.start()
    assert new_loader_started.wait(timeout=5)
    release_old_parser.set()
    old_thread.join(timeout=5)
    new_thread.join(timeout=5)

    assert old_thread.is_alive() is False
    assert new_thread.is_alive() is False
    assert old_errors == []
    assert old_results == [{"version": 2}]
    assert new_errors == []
    assert new_results == [{"version": 2}]
    assert policy_readiness_snapshot()["policies"]["sql_tool"] == {
        "status": "available"
    }


def test_source_change_between_final_check_and_commit_cannot_publish_old_value(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "commit-race.json"
    policy_path.write_text('{"version": 1}', encoding="utf-8")
    changed = False

    def change_source_before_commit(*_args: object) -> None:
        nonlocal changed
        if changed:
            return
        changed = True
        policy_path.write_text("{invalid-json", encoding="utf-8")

    monkeypatch.setattr(
        policy_availability_module,
        "_before_policy_commit",
        change_source_before_commit,
        raising=False,
    )

    with pytest.raises(PolicyUnavailableError):
        load_policy_file("opencode", policy_path, _json_object)

    assert changed is True
    assert policy_readiness_snapshot()["policies"]["opencode"] == {
        "status": "unavailable",
        "reason": "invalid",
    }


def test_unrelated_policy_load_completes_while_other_identity_final_read_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    policy_a = tmp_path / "policy-a.json"
    policy_b = tmp_path / "policy-b.json"
    policy_a.write_text('{"policy": "a"}', encoding="utf-8")
    policy_b.write_text('{"policy": "b"}', encoding="utf-8")
    a_blocked = threading.Event()
    release_a = threading.Event()
    a_results: list[dict[str, object]] = []
    b_results: list[dict[str, object]] = []
    b_completed = threading.Event()

    def block_policy_a(identity: tuple[str, Path], _fingerprint: str) -> None:
        if identity[0] == "policy_a":
            a_blocked.set()
            assert release_a.wait(timeout=5)

    monkeypatch.setattr(
        policy_availability_module,
        "_before_policy_commit",
        block_policy_a,
    )

    thread_a = threading.Thread(
        target=lambda: a_results.append(load_policy_file("policy_a", policy_a, _json_object))
    )
    thread_a.start()
    assert a_blocked.wait(timeout=5)

    def load_policy_b() -> None:
        b_results.append(load_policy_file("policy_b", policy_b, _json_object))
        b_completed.set()

    thread_b = threading.Thread(target=load_policy_b)
    thread_b.start()
    completed_before_release = b_completed.wait(timeout=1)
    release_a.set()
    thread_a.join(timeout=5)
    thread_b.join(timeout=5)

    assert completed_before_release is True
    assert thread_a.is_alive() is False
    assert thread_b.is_alive() is False
    assert a_results == [{"policy": "a"}]
    assert b_results == [{"policy": "b"}]


def test_change_after_authoritative_read_before_publish_is_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "post-read-race.json"
    policy_path.write_text('{"version": 1}', encoding="utf-8")
    changed = False

    def change_after_last_read(*_args: object) -> None:
        nonlocal changed
        if changed:
            return
        changed = True
        policy_path.write_text("{invalid-json", encoding="utf-8")

    monkeypatch.setattr(
        policy_availability_module,
        "_after_authoritative_policy_read",
        change_after_last_read,
        raising=False,
    )

    with pytest.raises(PolicyUnavailableError):
        load_policy_file("rbac", policy_path, _json_object)

    assert changed is True
    assert policy_readiness_snapshot()["policies"]["rbac"] == {
        "status": "unavailable",
        "reason": "invalid",
    }


def test_non_utf8_policy_invalidates_cached_value_without_leaking_details(
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "private-policy.json"
    policy_path.write_text('{"version": 1}', encoding="utf-8")
    assert load_policy_file("rbac", policy_path, _json_object) == {"version": 1}

    policy_path.write_bytes(b"\xffprivate-policy-content")
    with caplog.at_level(logging.WARNING):
        with pytest.raises(PolicyUnavailableError) as first:
            load_policy_file("rbac", policy_path, _json_object)
        with pytest.raises(PolicyUnavailableError):
            load_policy_file("rbac", policy_path, _json_object)

    warnings = [
        record
        for record in caplog.records
        if getattr(record, "event", "") == "policy_file_invalid"
    ]
    assert first.value.reason == "invalid"
    assert len(warnings) == 1
    assert str(policy_path) not in str(first.value)
    assert str(policy_path) not in caplog.text
    assert "private-policy-content" not in caplog.text
    assert policy_readiness_snapshot()["policies"]["rbac"] == {
        "status": "unavailable",
        "reason": "invalid",
    }


def test_non_utf8_change_after_publish_rolls_back_old_value(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "post-publish-race.json"
    policy_path.write_text('{"version": 1}', encoding="utf-8")
    changed = False

    def change_after_publish(*_args: object) -> None:
        nonlocal changed
        if changed:
            return
        changed = True
        policy_path.write_bytes(b"\xff")

    monkeypatch.setattr(
        policy_availability_module,
        "_after_policy_publish",
        change_after_publish,
        raising=False,
    )

    with pytest.raises(PolicyUnavailableError):
        load_policy_file("opencode", policy_path, _json_object)

    assert changed is True
    assert policy_readiness_snapshot()["policies"]["opencode"] == {
        "status": "unavailable",
        "reason": "invalid",
    }


def test_dependency_exception_after_publish_rolls_back_and_fails_closed(
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "rbac.json"
    policy_path.write_text('{"version": 1}', encoding="utf-8")
    dependency_calls = 0

    def failing_post_publish_dependency() -> str:
        nonlocal dependency_calls
        dependency_calls += 1
        if dependency_calls >= 3:
            raise RuntimeError("private-dependency-content")
        return "dependency-v1"

    with caplog.at_level(logging.WARNING):
        with pytest.raises(PolicyUnavailableError) as caught:
            load_policy_file(
                "rbac",
                policy_path,
                _json_object,
                dependency_version_loader=failing_post_publish_dependency,
            )

    assert caught.value.reason == "dependency_unavailable"
    assert "private-dependency-content" not in str(caught.value)
    assert "private-dependency-content" not in caplog.text
    assert policy_readiness_snapshot()["policies"]["rbac"] == {
        "status": "unavailable",
        "reason": "dependency_unavailable",
    }
