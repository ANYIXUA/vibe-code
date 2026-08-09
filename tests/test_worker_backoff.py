from __future__ import annotations

import asyncio
import logging

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.runtime import bind_runtime
from app.workers.codeagent_worker import run_worker_loop


def _raise_or_return(outcome: BaseException | None) -> None:
    if outcome is not None:
        raise outcome


def _worker_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "database_url_override": "sqlite:///:memory:",
        "worker_error_backoff_initial_seconds": 1.0,
        "worker_error_backoff_max_seconds": 2.0,
        "worker_error_backoff_multiplier": 2.0,
        "worker_error_backoff_jitter_ratio": 0.0,
    }
    values.update(overrides)
    return Settings(**values)


def _run_bound_loop(make_test_runtime, outcomes, *, sleep, should_stop=lambda: False) -> None:
    runtime = make_test_runtime(_worker_settings())
    with bind_runtime(runtime):
        run_worker_loop(
            "worker-1",
            consume_once=lambda _: _raise_or_return(next(outcomes)),
            sleep=sleep,
            should_stop=should_stop,
        )


def test_worker_loop_exponentially_backs_off_caps_and_resets_after_success(
    make_test_runtime,
) -> None:
    outcomes = iter(
        [
            RuntimeError("one"),
            RuntimeError("two"),
            RuntimeError("three"),
            None,
            RuntimeError("four"),
            KeyboardInterrupt(),
        ]
    )
    delays: list[float] = []

    _run_bound_loop(make_test_runtime, outcomes, sleep=delays.append)

    assert delays == [1.0, 2.0, 2.0, 1.0]


def test_worker_loop_logs_only_safe_structured_error_fields(
    make_test_runtime,
    caplog,
) -> None:
    outcomes = iter([RuntimeError("password=do-not-log"), KeyboardInterrupt()])

    with caplog.at_level(logging.ERROR, logger="app.workers.codeagent_worker"):
        _run_bound_loop(make_test_runtime, outcomes, sleep=lambda _: None)

    record = next(
        item for item in caplog.records if getattr(item, "event", "") == "worker_loop_error"
    )
    assert record.component == "worker"
    assert record.error_code == "WORKER_LOOP_ERROR"
    assert record.exception_type == "RuntimeError"
    assert record.attempt == 1
    assert record.retry_delay_ms == 1000
    assert "do-not-log" not in caplog.text
    assert record.exc_info is None


def test_worker_loop_stops_before_sleeping_after_a_failure(make_test_runtime) -> None:
    stop_checks = iter([False, True])
    delays: list[float] = []

    _run_bound_loop(
        make_test_runtime,
        iter([RuntimeError("failed")]),
        sleep=delays.append,
        should_stop=lambda: next(stop_checks),
    )

    assert delays == []


def test_worker_loop_stops_after_failure_sleep_before_consuming_again(
    make_test_runtime,
) -> None:
    stopped = False
    calls = 0

    def consume_once(_: str) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("failed")

    def sleep(_: float) -> None:
        nonlocal stopped
        stopped = True

    runtime = make_test_runtime(_worker_settings())
    with bind_runtime(runtime):
        run_worker_loop(
            "worker-1",
            consume_once=consume_once,
            sleep=sleep,
            should_stop=lambda: stopped,
        )

    assert calls == 1


@pytest.mark.parametrize("signal", [SystemExit(7), asyncio.CancelledError()])
def test_worker_loop_does_not_swallow_process_or_cancellation_signals(
    make_test_runtime,
    signal: BaseException,
) -> None:
    runtime = make_test_runtime(_worker_settings())
    with bind_runtime(runtime), pytest.raises(type(signal)):
        run_worker_loop(
            "worker-1",
            consume_once=lambda _: _raise_or_return(signal),
            sleep=lambda _: pytest.fail("signal must not enter retry sleep"),
            should_stop=lambda: False,
        )


def test_worker_loop_treats_keyboard_interrupt_as_a_clean_stop(make_test_runtime) -> None:
    runtime = make_test_runtime(_worker_settings())
    with bind_runtime(runtime):
        run_worker_loop(
            "worker-1",
            consume_once=lambda _: _raise_or_return(KeyboardInterrupt()),
            sleep=lambda _: pytest.fail("interrupt must not enter retry sleep"),
            should_stop=lambda: False,
        )


def test_worker_backoff_maximum_cannot_be_lower_than_initial_delay() -> None:
    with pytest.raises(ValidationError, match="worker error backoff maximum"):
        _worker_settings(
            worker_error_backoff_initial_seconds=3.0,
            worker_error_backoff_max_seconds=2.0,
        )
