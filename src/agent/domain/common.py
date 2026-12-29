from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping


class Role(str, Enum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class MessageContextPolicy(str, Enum):
    INCLUDE = "include"
    CONTINUATION_ONLY = "continuation_only"
    OMIT = "omit"


class Capability(str, Enum):
    TOOL_CALLING = "tool_calling"
    STREAMING = "streaming"
    REASONING = "reasoning"
    VISION = "vision"
    JSON_MODE = "json_mode"


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    parameters: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Message:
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
    content: str = ""
    reasoning_content: str = ""
