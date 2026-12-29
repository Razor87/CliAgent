from __future__ import annotations

import math
from dataclasses import dataclass

from agent.domain.response import ModelCallError, ModelCallErrorCategory


_RETRYABLE_CATEGORIES = frozenset(
    {
        ModelCallErrorCategory.SERVER,
        ModelCallErrorCategory.RATE_LIMIT,
    }
)


@dataclass(frozen=True, slots=True)
class ModelRetryPolicy:
    max_attempts: int = 2
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 5.0
    retry_transport: bool = False

    def __post_init__(self) -> None:
        if self.max_attempts <= 0:
            raise ValueError("max_attempts 必须大于 0")
        if (
            not math.isfinite(self.base_delay_seconds)
            or self.base_delay_seconds < 0
        ):
            raise ValueError("base_delay_seconds 必须是非负有限数")
        if (
            not math.isfinite(self.max_delay_seconds)
            or self.max_delay_seconds < 0
        ):
            raise ValueError("max_delay_seconds 必须是非负有限数")

    def should_retry(
        self,
        error: ModelCallError,
        *,
        emitted_output: bool,
    ) -> bool:
        if emitted_output or not error.retryable:
            return False
        if error.category in _RETRYABLE_CATEGORIES:
            return True
        return (
            self.retry_transport
            and error.category is ModelCallErrorCategory.TRANSPORT
        )

    def delay_for(
        self,
        error: ModelCallError,
        *,
        failed_attempt: int,
    ) -> float:
        if error.retry_after is not None and math.isfinite(error.retry_after):
            delay = max(0.0, error.retry_after)
        else:
            delay = self.base_delay_seconds * (2**failed_attempt)
        return min(delay, self.max_delay_seconds)
