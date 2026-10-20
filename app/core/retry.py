from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class ExponentialBackoff:
    base_seconds: float
    max_seconds: float
    multiplier: float
    jitter_ratio: float
    random_float: Callable[[], float]

    # 校验退避参数均为有限非负数，避免无效延时进入运行循环。
    def __post_init__(self) -> None:
        for field_name in ("base_seconds", "max_seconds", "multiplier", "jitter_ratio"):
            value = getattr(self, field_name)
            if not math.isfinite(value):
                raise ValueError(f"{field_name} must be finite")
            if value < 0:
                raise ValueError(f"{field_name} must be non-negative")

    # 根据尝试次数计算带抖动和上限保护的指数退避延时。
    def delay_for_attempt(self, attempt: int) -> float:
        if attempt < 1:
            raise ValueError("attempt must be at least 1")

        exponent = attempt - 1
        if self.base_seconds == 0 or self.max_seconds == 0:
            delay = 0.0
        elif exponent == 0:
            delay = min(self.max_seconds, self.base_seconds)
        elif self.multiplier == 0:
            delay = 0.0
        elif self.multiplier == 1:
            delay = min(self.max_seconds, self.base_seconds)
        elif self.multiplier > 1:
            if self.base_seconds >= self.max_seconds:
                delay = self.max_seconds
            else:
                saturation_exponent = (
                    math.log(self.max_seconds) - math.log(self.base_seconds)
                ) / math.log(self.multiplier)
                if exponent >= saturation_exponent:
                    delay = self.max_seconds
                else:
                    delay = math.exp(
                        math.log(self.base_seconds)
                        + exponent * math.log(self.multiplier)
                    )
        else:
            underflow_exponent = (
                math.log(math.ulp(0.0)) - math.log(self.base_seconds)
            ) / math.log(self.multiplier)
            if exponent >= underflow_exponent:
                delay = 0.0
            else:
                delay = min(
                    self.max_seconds,
                    math.exp(
                        math.log(self.base_seconds)
                        + exponent * math.log(self.multiplier)
                    ),
                )
        jitter = max(0.0, min(1.0, self.random_float())) * self.jitter_ratio
        return min(self.max_seconds, delay * (1 + jitter))
