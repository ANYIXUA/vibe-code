from __future__ import annotations

import math

import pytest

from app.core.retry import ExponentialBackoff


def test_backoff_is_capped_and_uses_injected_jitter() -> None:
    policy = ExponentialBackoff(1, 5, 2, 0.25, random_float=lambda: 1.0)

    assert [policy.delay_for_attempt(i) for i in (1, 2, 3, 4)] == [1.25, 2.5, 5.0, 5.0]


def test_backoff_saturates_without_overflow_for_extreme_attempts() -> None:
    policy = ExponentialBackoff(1.0, 5.0, 2.0, 0.25, random_float=lambda: 1.0)

    assert policy.delay_for_attempt(10**6) == 5.0


@pytest.mark.parametrize(
    "field_name",
    ["base_seconds", "max_seconds", "multiplier", "jitter_ratio"],
)
@pytest.mark.parametrize("invalid_value", [math.inf, math.nan])
def test_backoff_rejects_non_finite_numeric_parameters(
    field_name: str,
    invalid_value: float,
) -> None:
    values = {
        "base_seconds": 1.0,
        "max_seconds": 5.0,
        "multiplier": 2.0,
        "jitter_ratio": 0.25,
    }
    values[field_name] = invalid_value

    with pytest.raises(ValueError, match=f"{field_name} must be finite"):
        ExponentialBackoff(**values, random_float=lambda: 0.0)


def test_backoff_handles_equal_cap_and_huge_finite_multiplier() -> None:
    policy = ExponentialBackoff(2.0, 2.0, 1e308, 1.0, random_float=lambda: 1.0)

    assert policy.delay_for_attempt(10**6) == 2.0


def test_backoff_rejects_negative_jitter_ratio() -> None:
    with pytest.raises(ValueError, match="jitter_ratio must be non-negative"):
        ExponentialBackoff(1, 5, 2, -0.25, random_float=lambda: 1.0)


@pytest.mark.parametrize("field_name", ["base_seconds", "max_seconds", "multiplier"])
def test_backoff_rejects_negative_timing_values(field_name: str) -> None:
    values = {"base_seconds": 1, "max_seconds": 5, "multiplier": 2}
    values[field_name] = -1

    with pytest.raises(ValueError, match=f"{field_name} must be non-negative"):
        ExponentialBackoff(**values, jitter_ratio=0.25, random_float=lambda: 1.0)
