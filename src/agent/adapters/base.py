from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable

from agent.domain.common import Capability, StreamDelta
from agent.domain.model_config import ModelConfig
from agent.domain.request import ModelRequest
from agent.domain.response import FinishReason, ModelResponse

DeltaCallback = Callable[[StreamDelta], None]


def normalize_finish_reason(
    raw_finish_reason: str | None,
    config: ModelConfig,
    *,
    local_cancelled: bool = False,
) -> FinishReason:
    if local_cancelled:
        return FinishReason.CANCELLED_BY_USER
    if raw_finish_reason is None:
        return FinishReason.UNKNOWN
    profile = config.provider_profile
    if profile is None:
        return FinishReason.UNKNOWN
    return profile.finish_reason_map.get(raw_finish_reason, FinishReason.UNKNOWN)


class ModelAdapter(ABC):
    def __init__(self, config: ModelConfig) -> None:
        self.config = config

    @property
    @abstractmethod
    def supported_capabilities(self) -> frozenset[Capability]:
        raise NotImplementedError

    @abstractmethod
    def complete(
        self,
        request: ModelRequest,
        *,
        on_delta: DeltaCallback | None = None,
        timeout_seconds: float | None = None,
    ) -> ModelResponse:
        raise NotImplementedError
