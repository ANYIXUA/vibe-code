from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class ExponentialBackoff:
    base_seconds: float
    max_seconds: float
    multiplier: float
    jitter_ratio: float
    random_float: Callable[[], float]

    def delay_for_attempt(self, attempt: int) -> float:
        if attempt < 1:
            raise ValueError("attempt must be at least 1")

        delay = min(self.max_seconds, self.base_seconds * self.multiplier ** (attempt - 1))
        jitter = max(0.0, min(1.0, self.random_float())) * self.jitter_ratio
        return min(self.max_seconds, delay * (1 + jitter))
