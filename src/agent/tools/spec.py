"""工具契约、上下文、执行结果和参数校验。

ToolSpec 是工具名称、Schema、风险等级、动作类型、执行模式和 handler 的
唯一来源；发送给模型的 ToolDefinition 由它生成，避免 Schema 与实际实现
漂移。资源解析器必须只返回经过 ResourceGuard 校验的资源集合。
"""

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
    """工具风险等级；HIGH 会触发执行前审计屏障。"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True, slots=True)
class ToolContext:
    """一次 Agent 运行的不可变工具执行上下文。"""

    workspace_root: Path
    resource_guard: ResourceGuard
    conversation_id: str | None = None
    task_id: str | None = None
    trace_id: str | None = None
    task_budget: TaskBudget | None = None
    skill_snapshots: Mapping[str, SkillRuntime] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ToolInvocation:
    """传入 handler 的已验证调用参数和资源集合。"""

    arguments: Mapping[str, Any]
    context: ToolContext
    resources: ResourceSet
    execution_id: str | None = None


@dataclass(frozen=True, slots=True)
class ToolResult:
    """工具执行结果；失败时生成带稳定 error_code 的模型可见文本。"""

    execution_id: str
    success: bool
    content: str
    error_code: str | None = None

    def model_content(self) -> str:
        """把结果转换成回填到消息历史的文本。"""
        if self.success:
            return self.content
        return f"ERROR[{self.error_code or 'tool_error'}]: {self.content}"


ResourceResolver = Callable[[Mapping[str, Any], ToolContext], ResourceSet]
ToolHandler = Callable[[ToolInvocation], str | SandboxCommand]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """一个工具的完整安全与运行契约。"""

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
    """把已加载 Skill 的不可变快照以只读方式挂载到沙箱。"""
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
    """按 ToolSpec 的 JSON Schema 子集校验参数。

    校验失败抛出 ToolValidationError，由 ToolExecutor 转为拒绝执行。
    """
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
    """递归校验单个值；bool 不被当作 integer。"""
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
