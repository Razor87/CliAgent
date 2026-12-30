"""跨模块共享的基础领域值对象。

这里定义的模型只描述 Agent 内部的事实和状态，不包含持久化、网络请求或
工具执行逻辑。所有对象默认不可变，避免上下文、持久化层和工具层互相
修改同一份消息或工具调用记录。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping


class Role(str, Enum):
    """对话消息在模型协议中的角色。"""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class MessageContextPolicy(str, Enum):
    """声明一条历史消息允许如何进入后续模型上下文。"""

    INCLUDE = "include"
    CONTINUATION_ONLY = "continuation_only"
    OMIT = "omit"


class Capability(str, Enum):
    """模型配置声明的可选能力；调用方据此选择对应协议分支。"""

    TOOL_CALLING = "tool_calling"
    STREAMING = "streaming"
    REASONING = "reasoning"
    VISION = "vision"
    JSON_MODE = "json_mode"


@dataclass(frozen=True, slots=True)
class ToolCall:
    """模型提出的一次工具调用请求，参数已解析为映射结构。"""

    id: str
    name: str
    arguments: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """发送给模型的工具契约，由 ToolSpec 转换而来。"""

    name: str
    description: str
    parameters: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Message:
    """统一的消息领域对象。

    除普通文本外，它还保存推理内容、工具调用、工具结果、上下文策略和
    截断标记。Adapter 负责把它转换成供应商协议，而不是让业务层直接
    构造供应商专有消息。
    """

    role: Role
    content: str | None = None
    reasoning_content: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None
    provider_metadata: Mapping[str, Any] = field(default_factory=dict)
    context_policy: MessageContextPolicy = MessageContextPolicy.INCLUDE
    truncated: bool = False
    turn_finish_reason: str | None = None


@dataclass(frozen=True, slots=True)
class SkillRuntime:
    """一次 Skill 调用的受控运行时信息，绑定不可变快照和脚本哈希。"""

    skill_id: str
    version: str
    manifest_hash: str
    snapshot_root: Path
    script_hashes: Mapping[str, str]
    scripts_allowed: bool
    call_mode: str = ""
    interpreter: str = "python3"


@dataclass(frozen=True, slots=True)
class StreamDelta:
    """模型流式响应中的一个增量片段，正文与推理内容分开传递。"""

    content: str = ""
    reasoning_content: str = ""
