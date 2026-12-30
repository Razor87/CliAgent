"""模型、推理历史和供应商 Profile 的配置值对象。

这些对象由 config_loader 构造，Adapter 读取其中的协议差异。供应商专有
字段被隔离在 ProviderProfile 中，避免在 AgentLoop 中出现供应商分支。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping

from .common import Capability
from .response import FinishReason, ModelCallErrorCategory


class ModelProtocol(str, Enum):
    """当前支持的模型协议族。"""

    OPENAI_COMPATIBLE = "openai_compatible"


class ReasoningHistoryMode(str, Enum):
    """历史推理内容在后续请求中的保留策略。"""

    REQUIRED_WITH_TOOLS = "required_with_tools"
    PRESERVE_WHEN_ENABLED = "preserve_when_enabled"
    OPTIONAL = "optional"
    NEVER_REPLAY = "never_replay"


class ReasoningRequestStyle(str, Enum):
    """启用推理能力时，供应商请求参数采用的样式。"""

    NONE = "none"
    DEEPSEEK_THINKING = "deepseek_thinking"
    ENABLE_THINKING = "enable_thinking"


@dataclass(frozen=True, slots=True)
class ReasoningHistoryPolicy:
    """推理历史留存模式及是否保留原文的策略。"""

    mode: ReasoningHistoryMode
    preserve_unchanged: bool = True


@dataclass(frozen=True, slots=True)
class ProviderProfile:
    """供应商协议的声明式差异映射和参数约定。"""

    version: str
    api_surface: str
    finish_reason_map: Mapping[str, FinishReason]
    reasoning_history: ReasoningHistoryPolicy
    reasoning_request_style: ReasoningRequestStyle = ReasoningRequestStyle.NONE
    error_code_map: Mapping[str, ModelCallErrorCategory] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TokenizerConfig:
    """模型 Token 预算使用的本地词表和安全余量配置。"""

    id: str
    safety_margin_ratio: float = 0.10
    minimum_margin_tokens: int = 256


@dataclass(frozen=True, slots=True)
class ModelConfig:
    """一个模型配置 ID 对应的完整运行参数。

    `configured_capabilities` 来自配置文件，`verified_capabilities` 表示
    经过实际验证的能力；两者分离可防止把未确认能力当作事实使用。
    """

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
