from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping

from agent.domain.common import SkillRuntime
from agent.domain.execution import (
    ExecutionMode,
    SandboxCommand,
    SandboxMount,
    TaskBudget,
)
from agent.security.resource_guard import ResourceGuard
from agent.security.types import ActionType, ResourceSet
from agent.utils.exceptions import ToolValidationError


class ToolRisk(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True, slots=True)
class ToolContext:
    workspace_root: Path
    resource_guard: ResourceGuard
    conversation_id: str | None = None
    task_id: str | None = None
    trace_id: str | None = None
    task_budget: TaskBudget | None = None
    skill_snapshots: Mapping[str, SkillRuntime] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ToolInvocation:
    arguments: Mapping[str, Any]
    context: ToolContext
    resources: ResourceSet
    execution_id: str | None = None


@dataclass(frozen=True, slots=True)
class ToolResult:
    execution_id: str
    success: bool
    content: str
    error_code: str | None = None

    def model_content(self) -> str:
        if self.success:
            return self.content
        return f"ERROR[{self.error_code or 'tool_error'}]: {self.content}"


ResourceResolver = Callable[[Mapping[str, Any], ToolContext], ResourceSet]
ToolHandler = Callable[[ToolInvocation], str | SandboxCommand]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: Mapping[str, Any]
    action: ActionType
    risk: ToolRisk
    execution_mode: ExecutionMode
    resource_resolver: ResourceResolver
    handler: ToolHandler
    idempotent: bool = False
    requires_approval: bool = False


def sandbox_skill_mounts(
    context: ToolContext,
) -> tuple[SandboxMount, ...]:
    return tuple(
        SandboxMount(
            source=str(runtime.snapshot_root),
            target=f"/skills/{skill_id}",
            readonly=True,
        )
        for skill_id, runtime in sorted(context.skill_snapshots.items())
    )


def validate_arguments(
    schema: Mapping[str, Any], arguments: Mapping[str, Any]
) -> None:
    if schema.get("type") != "object":
        raise ToolValidationError("根 Schema 必须是 object")
    if not isinstance(arguments, Mapping):
        raise ToolValidationError("工具参数必须是 JSON 对象")

    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if not isinstance(properties, Mapping) or not isinstance(required, list):
        raise ToolValidationError("工具 Schema 的 properties/required 非法")

    for key in required:
        if key not in arguments:
            raise ToolValidationError(f"缺少必填参数: {key}")
    if schema.get("additionalProperties") is False:
        unknown = set(arguments) - set(properties)
        if unknown:
            raise ToolValidationError(
                f"存在未声明参数: {', '.join(sorted(unknown))}"
            )
    for key, value in arguments.items():
        child_schema = properties.get(key)
        if child_schema is None:
            continue
        _validate_value(key, value, child_schema)


def _validate_value(name: str, value: Any, schema: Mapping[str, Any]) -> None:
    expected = schema.get("type")
    if expected == "string":
        if not isinstance(value, str):
            raise ToolValidationError(f"{name} 必须是字符串")
        if len(value) < schema.get("minLength", 0):
            raise ToolValidationError(f"{name} 长度不足")
        max_length = schema.get("maxLength")
        if max_length is not None and len(value) > max_length:
            raise ToolValidationError(f"{name} 长度超过上限")
    elif expected == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ToolValidationError(f"{name} 必须是整数")
        if "minimum" in schema and value < schema["minimum"]:
            raise ToolValidationError(f"{name} 小于最小值")
        if "maximum" in schema and value > schema["maximum"]:
            raise ToolValidationError(f"{name} 大于最大值")
    elif expected == "boolean":
        if not isinstance(value, bool):
            raise ToolValidationError(f"{name} 必须是布尔值")
    elif expected == "array":
        if not isinstance(value, list):
            raise ToolValidationError(f"{name} 必须是数组")
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise ToolValidationError(f"{name} 元素数量不足")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ToolValidationError(f"{name} 元素数量超过上限")
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for index, item in enumerate(value):
                _validate_value(f"{name}[{index}]", item, item_schema)
