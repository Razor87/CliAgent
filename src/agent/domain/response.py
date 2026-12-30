"""模型响应的统一领域结构和错误分类。

不同供应商的原始 finish_reason 必须先由 Adapter 归一化成本模块的
FinishReason。输出状态单独记录，使 AgentLoop 能区分完整回答、部分回答
和完全缺失的输出，而不必从文本内容猜测。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from .common import ToolCall


class FinishReason(str, Enum):
    """跨模型统一的终止原因。"""

    STOP = "stop"
    TOOL_CALLS = "tool_calls"
    LENGTH = "length"
    CONTEXT_LENGTH_EXCEEDED = "context_length_exceeded"
    CONTENT_FILTER = "content_filter"
    RESOURCE_EXHAUSTED = "resource_exhausted"
    CANCELLED_BY_USER = "cancelled_by_user"
    ABORTED_UPSTREAM = "aborted_upstream"
    UNKNOWN = "unknown"


class OutputState(str, Enum):
    """某一类模型输出是否完整。"""

    ABSENT = "absent"
    COMPLETE = "complete"
    PARTIAL = "partial"


class ModelCallErrorCategory(str, Enum):
    """模型调用错误的稳定分类，重试策略只依赖分类而非供应商文本。"""

    TRANSPORT = "transport"
    PROTOCOL = "protocol"
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    SERVER = "server"
    INVALID_STREAM = "invalid_stream"


@dataclass(frozen=True, slots=True)
class UsageInfo:
    """供应商返回的 Token 使用量。"""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass(frozen=True, slots=True)
class ModelResponse:
    """一次模型调用的归一化结果及协议元数据。"""

    content: str
    reasoning_content: str | None
    tool_calls: tuple[ToolCall, ...]
    finish_reason: FinishReason
    raw_finish_reason: str | None
    content_state: OutputState
    reasoning_state: OutputState
    tool_calls_state: OutputState
    usage: UsageInfo | None
    provider_metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def truncated(self) -> bool:
        """任一部分输出不完整时，整条响应都视为被截断。"""
        return (
            self.content_state is OutputState.PARTIAL
            or self.reasoning_state is OutputState.PARTIAL
            or self.tool_calls_state is OutputState.PARTIAL
        )


class ModelCallError(Exception):
    """可由 Adapter 抛出、由 AgentLoop 分类处理的模型调用错误。"""

    def __init__(
        self,
        *,
        category: ModelCallErrorCategory,
        message: str,
        retryable: bool = False,
        retry_after: float | None = None,
        raw_error_code: str | None = None,
        provider_metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """保存稳定错误分类，以及是否可重试和供应商建议的退避时间。"""
        super().__init__(message)
        self.category = category
        self.retryable = retryable
        self.retry_after = retry_after
        self.raw_error_code = raw_error_code
        self.provider_metadata = dict(provider_metadata or {})
