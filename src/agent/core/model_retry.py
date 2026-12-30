"""模型调用的有限重试与退避策略。

重试只针对明确可恢复的供应商错误，并且禁止在已经向调用方输出流式片段
后重试，避免重复文本或重复副作用。工具调用请求本身不由这里盲目重试，
是否允许重试由仓储和上层执行状态机共同决定。
"""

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
    """模型请求的重试次数、退避上限和传输错误策略。"""

    max_attempts: int = 2
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 5.0
    retry_transport: bool = False

    def __post_init__(self) -> None:
        """拒绝非正尝试次数和非有限/负退避时间。"""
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
        """判断当前失败是否允许再次请求同一模型。"""
        if emitted_output or not error.retryable:
            # 已输出片段时重试会让用户看到重复内容，因此直接失败。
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
        """计算本次重试前的等待时间。

        优先遵守供应商 Retry-After；否则使用指数退避，并始终受最大延迟
        上限约束。
        """
        if error.retry_after is not None and math.isfinite(error.retry_after):
            delay = max(0.0, error.retry_after)
        else:
            delay = self.base_delay_seconds * (2**failed_attempt)
        return min(delay, self.max_delay_seconds)
