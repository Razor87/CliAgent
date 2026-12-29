from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from .common import ToolCall


class FinishReason(str, Enum):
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
    ABSENT = "absent"
    COMPLETE = "complete"
    PARTIAL = "partial"


class ModelCallErrorCategory(str, Enum):
    TRANSPORT = "transport"
    PROTOCOL = "protocol"
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    SERVER = "server"
    INVALID_STREAM = "invalid_stream"


@dataclass(frozen=True, slots=True)
class UsageInfo:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass(frozen=True, slots=True)
class ModelResponse:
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
        return (
            self.content_state is OutputState.PARTIAL
            or self.reasoning_state is OutputState.PARTIAL
            or self.tool_calls_state is OutputState.PARTIAL
        )


class ModelCallError(Exception):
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
        super().__init__(message)
        self.category = category
        self.retryable = retryable
        self.retry_after = retry_after
        self.raw_error_code = raw_error_code
        self.provider_metadata = dict(provider_metadata or {})
