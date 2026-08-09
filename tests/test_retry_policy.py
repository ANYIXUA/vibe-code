from __future__ import annotations

from app.core.retry import ExponentialBackoff


def test_backoff_is_capped_and_uses_injected_jitter() -> None:
    policy = ExponentialBackoff(1, 5, 2, 0.25, random_float=lambda: 1.0)

    assert [policy.delay_for_attempt(i) for i in (1, 2, 3, 4)] == [1.25, 2.5, 5.0, 5.0]
