"""受控 Shell 命令工具定义。

工具只接受 argv 数组，不解析 shell 语法；默认在 isolated_copy 中写入，
可写宿主工作区和受控联网通过独立工具名显式注册，避免模型用普通命令
暗中扩大权限。
"""

from __future__ import annotations

from typing import Any, Mapping

from agent.domain.execution import (
    CapabilityDemand,
    ExecutionMode,
    SandboxCommand,
)
from agent.security.resource_guard import ResourceAccessError
from agent.security.types import ActionType, ResourceSet
from agent.tools.registry import ToolRegistry
from agent.tools.spec import (
    ToolContext,
    ToolInvocation,
    ToolRisk,
    ToolSpec,
    sandbox_skill_mounts,
)
from agent.utils.exceptions import ToolExecutionError


def _resolve_workspace(
    arguments: Mapping[str, Any], context: ToolContext
) -> ResourceSet:
    """校验 cwd 是授权工作区内的目录。"""
    cwd = arguments.get("cwd", ".")
    assert isinstance(cwd, str)
    resource = context.resource_guard.normalize_relative(
        cwd,
        workspace_root=context.workspace_root,
    )
    if resource.resource_type != "directory":
        raise ResourceAccessError("cwd 必须是授权工作区内的目录")
    return ResourceSet((resource,))


def _build_sandbox_command(
    invocation: ToolInvocation,
    *,
    workspace_write: bool = False,
    network: bool = False,
) -> SandboxCommand:
    """构造 argv 沙箱命令，并声明所需的写入/网络能力。"""
    raw_command = invocation.arguments["command"]
    assert isinstance(raw_command, list)
    if not raw_command:
        raise ToolExecutionError("command 不能为空")
    command = tuple(str(part) for part in raw_command)
    if any(not part or "\x00" in part for part in command):
        raise ToolExecutionError("command 参数不能为空或包含 NUL")
    resource = invocation.resources.resources[0]
    return SandboxCommand(
        command=command,
        cwd_relative_parts=resource.relative_parts,
        workspace_root=str(invocation.context.workspace_root),
        capability_demand=CapabilityDemand(
            requires_workspace_write=workspace_write,
            requires_temporary_write=not workspace_write,
            requires_network=network,
        ),
        mounts=sandbox_skill_mounts(invocation.context),
    )


def register_command_tools(
    registry: ToolRegistry,
    *,
    workspace_write: bool = False,
    network: bool = False,
    tool_name: str | None = None,
) -> None:
    """注册一种命令工具变体；默认使用隔离副本、不可写宿主、不联网。"""
    if tool_name is None:
        if workspace_write and network:
            name = "run_command_networked_workspace_write"
        elif workspace_write:
            name = "run_command_workspace_write"
        elif network:
            name = "run_command_networked"
        else:
            name = "run_command"
    else:
        name = tool_name
    access = "authorized host workspace" if workspace_write else "isolated copy"
    network_text = " through a controlled internal proxy" if network else ""
    description = (
        f"Run an argv-style command in an {access}{network_text}. "
        "Shell syntax is not supported."
    )
    registry.register(
        ToolSpec(
            name=name,
            description=description,
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 256,
                        "items": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 4096,
                        },
                        "description": "Command and arguments as an argv array",
                    },
                    "cwd": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 1024,
                        "description": "Workspace-relative working directory",
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            action=ActionType.EXECUTE,
            risk=ToolRisk.HIGH,
            execution_mode=ExecutionMode.SANDBOX,
            resource_resolver=_resolve_workspace,
            handler=lambda invocation: _build_sandbox_command(
                invocation,
                workspace_write=workspace_write,
                network=network,
            ),
            idempotent=False,
        )
    )
