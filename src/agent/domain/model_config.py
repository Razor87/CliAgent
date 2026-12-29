from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping

from .common import Capability
from .response import FinishReason, ModelCallErrorCategory


class ModelProtocol(str, Enum):
    OPENAI_COMPATIBLE = "openai_compatible"


class ReasoningHistoryMode(str, Enum):
    REQUIRED_WITH_TOOLS = "required_with_tools"
    PRESERVE_WHEN_ENABLED = "preserve_when_enabled"
    OPTIONAL = "optional"
    NEVER_REPLAY = "never_replay"


class ReasoningRequestStyle(str, Enum):
    NONE = "none"
    DEEPSEEK_THINKING = "deepseek_thinking"
    ENABLE_THINKING = "enable_thinking"


@dataclass(frozen=True, slots=True)
class ReasoningHistoryPolicy:
    mode: ReasoningHistoryMode
    preserve_unchanged: bool = True


@dataclass(frozen=True, slots=True)
class ProviderProfile:
    version: str
    api_surface: str
    finish_reason_map: Mapping[str, FinishReason]
    reasoning_history: ReasoningHistoryPolicy
    reasoning_request_style: ReasoningRequestStyle = ReasoningRequestStyle.NONE
    error_code_map: Mapping[str, ModelCallErrorCategory] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TokenizerConfig:
    id: str
    safety_margin_ratio: float = 0.10
    minimum_margin_tokens: int = 256


@dataclass(frozen=True, slots=True)
class ModelConfig:
    config_id: str
    provider: str
    protocol: ModelProtocol
    model: str
    api_key_env: str
    base_url: str | None = None
    base_url_env: str | None = None
    model_env: str | None = None
    configured_capabilities: frozenset[Capability] = frozenset()
    verified_capabilities: frozenset[Capability] | None = None
    context_window: int = 128_000
    max_output_tokens: int = 8_192
    request_timeout_seconds: float = 120.0
    tokenizer: TokenizerConfig | None = None
    provider_profile: ProviderProfile | None = None
