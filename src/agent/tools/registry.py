from __future__ import annotations

from agent.domain.common import ToolDefinition

from .spec import ToolSpec, validate_arguments


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"工具重复注册: {spec.name}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        try:
            return self._tools[name]
        except KeyError as exc:
            raise KeyError(f"未知工具: {name}") from exc

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(
            ToolDefinition(
                name=spec.name,
                description=spec.description,
                parameters=spec.parameters,
            )
            for spec in self._tools.values()
        )

    def validate(self, name: str, arguments: dict[str, object]) -> ToolSpec:
        spec = self.get(name)
        validate_arguments(spec.parameters, arguments)
        return spec
