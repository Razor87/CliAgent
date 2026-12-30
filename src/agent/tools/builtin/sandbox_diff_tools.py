"""隔离副本变更的预览和受控应用工具。"""

from __future__ import annotations

import json
from typing import Any, Mapping

from agent.domain.execution import ExecutionMode
from agent.sandbox.runner import SandboxRunner
from agent.security.types import ActionType, ResourceSet
from agent.tools.registry import ToolRegistry
from agent.tools.spec import (
    ToolContext,
    ToolInvocation,
    ToolRisk,
    ToolSpec,
)
from agent.utils.exceptions import SandboxError, ToolExecutionError


def register_sandbox_diff_tools(
    registry: ToolRegistry,
    *,
    runner: SandboxRunner,
    enable_apply: bool = False,
) -> None:
    """注册只读预览工具，并在允许写回时注册审批后的应用工具。"""
    def resolve_workspace(
        arguments: Mapping[str, Any], context: ToolContext
    ) -> ResourceSet:
        """解析当前任务授权工作区。"""
        resource = context.resource_guard.normalize_relative(
            ".",
            workspace_root=context.workspace_root,
        )
        return ResourceSet((resource,))

    def preview(invocation: ToolInvocation) -> str:
        """返回隔离副本相对基线的变更方案，不修改宿主文件。"""
        if not invocation.context.task_id:
            raise ToolExecutionError("当前调用缺少 task_id")
        try:
            changes = runner.preview_changes(invocation.context.task_id)
        except SandboxError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return json.dumps(
            [
                {
                    "path": change.relative_path,
                    "change_type": change.change_type.value,
                    "size": change.size,
                    "sha256": change.sha256,
                    "previous_sha256": change.previous_sha256,
                    "diff": change.diff,
                    "conflict": change.conflict,
                    "binary": change.binary,
                }
                for change in changes
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def apply(invocation: ToolInvocation) -> str:
        """应用用户明确选中的变更路径，失败时由 Runner 事务回滚。"""
        if not invocation.context.task_id:
            raise ToolExecutionError("当前调用缺少 task_id")
        raw_paths = invocation.arguments["paths"]
        assert isinstance(raw_paths, list)
        try:
            applied = runner.apply_changes(
                invocation.context.task_id,
                paths=tuple(str(path) for path in raw_paths),
                resource_guard=invocation.context.resource_guard,
            )
        except (SandboxError, OSError) as exc:
            raise ToolExecutionError(str(exc)) from exc
        return json.dumps(
            {
                "applied": [
                    {
                        "path": change.relative_path,
                        "change_type": change.change_type.value,
                    }
                    for change in applied
                ]
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    registry.register(
        ToolSpec(
            name="preview_isolated_changes",
            description=(
                "Preview file additions, modifications and deletions produced "
                "inside the current task's isolated workspace copy."
            ),
            parameters={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            action=ActionType.READ,
            risk=ToolRisk.LOW,
            execution_mode=ExecutionMode.LOCAL,
            resource_resolver=resolve_workspace,
            handler=preview,
            idempotent=True,
        )
    )
    if enable_apply:
        registry.register(
            ToolSpec(
                name="apply_isolated_changes",
                description=(
                    "Apply explicitly selected isolated-copy changes to the "
                    "authorized host workspace after approval."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "paths": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 100,
                            "items": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 1024,
                            },
                        }
                    },
                    "required": ["paths"],
                    "additionalProperties": False,
                },
                action=ActionType.WRITE,
                risk=ToolRisk.HIGH,
                execution_mode=ExecutionMode.LOCAL,
                resource_resolver=resolve_workspace,
                handler=apply,
                idempotent=False,
                requires_approval=True,
            )
        )
