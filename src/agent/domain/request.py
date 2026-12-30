"""模型请求的统一领域结构。

ModelRequest 是 Adapter 的输入边界。它只包含经过上层准备的上下文、
工具契约和生成参数，不携带供应商客户端或任何安全决策结果。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from .common import Message, ToolDefinition


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """一次完整模型调用所需的输入。

    `provider_options` 只供 Adapter 解释，业务层不能依赖其内部结构；
    `metadata` 用于记录追踪信息，不参与模型协议序列化。
    """

    messages: tuple[Message, ...]
    tools: tuple[ToolDefinition, ...] = ()
    max_output_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    stop: tuple[str, ...] = ()
    reasoning_enabled: bool | None = None
    reasoning_effort: str | None = None
    provider_options: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)
