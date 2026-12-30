"""工具注册和名称/参数查询。"""

from __future__ import annotations

from agent.domain.common import ToolDefinition

from .spec import ToolSpec, validate_arguments


class ToolRegistry:
    """进程内工具目录；名称唯一且定义顺序稳定。"""

    def __init__(self) -> None:
        """创建空注册表。"""
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        """注册新工具；重名直接失败，避免后注册者覆盖安全契约。"""
        if spec.name in self._tools:
            raise ValueError(f"工具重复注册: {spec.name}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        """按名称获取工具规格。"""
        try:
            return self._tools[name]
        except KeyError as exc:
            raise KeyError(f"未知工具: {name}") from exc

    def definitions(self) -> tuple[ToolDefinition, ...]:
        """从 ToolSpec 生成模型可见工具定义。"""
        return tuple(
            ToolDefinition(
                name=spec.name,
                description=spec.description,
                parameters=spec.parameters,
            )
            for spec in self._tools.values()
        )

    def validate(self, name: str, arguments: dict[str, object]) -> ToolSpec:
        """查询并校验参数，返回对应 ToolSpec。"""
        spec = self.get(name)
        validate_arguments(spec.parameters, arguments)
        return spec
