"""项目 Dockerfile 的受控镜像构建工具。"""

from __future__ import annotations

import json
from typing import Any, Mapping

from agent.domain.execution import ExecutionMode
from agent.sandbox.image_manager import ProjectImageBuilder
from agent.security.types import ActionType, ResourceSet
from agent.tools.registry import ToolRegistry
from agent.tools.spec import (
    ToolContext,
    ToolInvocation,
    ToolRisk,
    ToolSpec,
)
from agent.utils.exceptions import SandboxError, ToolExecutionError


def register_build_tools(
    registry: ToolRegistry,
    *,
    builder: ProjectImageBuilder,
    default_dockerfile: str = "Dockerfile",
) -> None:
    """注册高风险项目镜像构建工具。"""
    def resolve_workspace(
        arguments: Mapping[str, Any], context: ToolContext
    ) -> ResourceSet:
        """构建操作绑定当前授权工作区。"""
        resource = context.resource_guard.normalize_relative(
            ".",
            workspace_root=context.workspace_root,
        )
        return ResourceSet((resource,))

    def build_image(invocation: ToolInvocation) -> str:
        """在过滤后的构建上下文中执行受限 buildx 构建。"""
        dockerfile = invocation.arguments.get(
            "dockerfile", default_dockerfile
        )
        assert isinstance(dockerfile, str)
        if not invocation.execution_id:
            raise ToolExecutionError("镜像构建缺少 Execution ID")
        remaining = None
        if invocation.context.task_budget is not None:
            remaining = (
                invocation.context.task_budget.remaining_seconds()
            )
            if remaining is not None and remaining <= 0:
                raise ToolExecutionError("任务超过总时间预算")
        try:
            built = builder.build(
                workspace_root=invocation.context.workspace_root,
                dockerfile=dockerfile,
                execution_id=invocation.execution_id,
                timeout_seconds=remaining,
            )
        except SandboxError as exc:
            raise ToolExecutionError(str(exc)) from exc
        output = built.output.strip()
        # 构建日志可能很长，只保留尾部便于排障。
        if len(output) > 2000:
            output = output[-2000:]
        return json.dumps(
            {
                "tag": built.tag,
                "image_id": built.image_id,
                "duration_ms": built.duration_ms,
                "output": output,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    registry.register(
        ToolSpec(
            name="build_project_image",
            description=(
                "Build the project Dockerfile in a filtered, network-disabled "
                "Docker build context and register the resulting image ID."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "dockerfile": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 1024,
                        "description": "Workspace-relative Dockerfile path",
                    }
                },
                "additionalProperties": False,
            },
            action=ActionType.EXECUTE,
            risk=ToolRisk.HIGH,
            execution_mode=ExecutionMode.LOCAL,
            resource_resolver=resolve_workspace,
            handler=build_image,
            idempotent=False,
        )
    )
