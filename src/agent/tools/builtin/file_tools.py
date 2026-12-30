"""本地文件读取、写入、删除和目录列举工具。

所有路径由 ResourceGuard 解析为授权资源；读工具限制单次大小，写工具
原子替换，删除工具只允许普通文件。写入/删除是否注册由安全配置决定。
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from agent.domain.execution import ExecutionMode
from agent.security.resource_guard import ResourceAccessError
from agent.security.types import ActionType, ResourceSet
from agent.tools.registry import ToolRegistry
from agent.tools.spec import (
    ToolContext,
    ToolInvocation,
    ToolRisk,
    ToolSpec,
)
from agent.utils.exceptions import ToolExecutionError


def _resolve_path(
    arguments: Mapping[str, Any], context: ToolContext
) -> ResourceSet:
    """只读解析工作区相对路径。"""
    path = arguments["path"]
    assert isinstance(path, str)
    resource = context.resource_guard.normalize_relative(
        path,
        workspace_root=context.workspace_root,
    )
    return ResourceSet((resource,))


def _read_file(invocation: ToolInvocation) -> str:
    """读取文本文件并限制为 64KiB，超限时附加截断标记。"""
    resource = invocation.resources.resources[0]
    try:
        with invocation.context.resource_guard.open_regular_file(resource) as stream:
            raw = stream.read(64 * 1024 + 1)
    except (OSError, ResourceAccessError) as exc:
        raise ToolExecutionError(f"读取文件失败: {exc}") from exc
    truncated = len(raw) > 64 * 1024
    if truncated:
        raw = raw[: 64 * 1024]
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        text += "\n...[file truncated at 65536 bytes]"
    return text


def _list_directory(invocation: ToolInvocation) -> str:
    """列出授权目录项，输出为紧凑 JSON。"""
    resource = invocation.resources.resources[0]
    try:
        entries = invocation.context.resource_guard.list_directory(resource)
    except (OSError, ResourceAccessError) as exc:
        raise ToolExecutionError(f"列目录失败: {exc}") from exc
    return json.dumps(entries, ensure_ascii=False, separators=(",", ":"))


def _resolve_write_path(
    arguments: Mapping[str, Any], context: ToolContext
) -> ResourceSet:
    """解析写入目标并记录已有文件哈希，供审批/覆盖前校验。"""
    path = arguments["path"]
    assert isinstance(path, str)
    resource = context.resource_guard.normalize_write_target(
        path,
        workspace_root=context.workspace_root,
    )
    if Path(resource.canonical_path).exists():
        resource = replace(
            resource,
            content_hash=context.resource_guard.sha256_regular_file(
                resource
            ),
        )
    return ResourceSet((resource,))


def _resolve_delete_path(
    arguments: Mapping[str, Any], context: ToolContext
) -> ResourceSet:
    """解析删除目标并确认它是存在且可哈希的普通文件。"""
    resource = _resolve_write_path(arguments, context).resources[0]
    if not Path(resource.canonical_path).exists():
        raise ResourceAccessError("删除目标不存在")
    resource = replace(
        resource,
        content_hash=context.resource_guard.sha256_regular_file(resource),
    )
    return ResourceSet((resource,))


def _write_file(invocation: ToolInvocation) -> str:
    """原子写入 UTF-8 文本，限制内容大小并返回写入摘要。"""
    raw_content = invocation.arguments["content"]
    assert isinstance(raw_content, str)
    data = raw_content.encode("utf-8")
    if len(data) > 256 * 1024:
        raise ToolExecutionError("写入内容超过 262144 字节上限")
    resource = invocation.resources.resources[0]
    try:
        invocation.context.resource_guard.write_bytes(resource, data)
    except (OSError, ResourceAccessError) as exc:
        raise ToolExecutionError(f"写入文件失败: {exc}") from exc
    return json.dumps(
        {
            "path": "/".join(resource.relative_parts),
            "bytes_written": len(data),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _delete_file(invocation: ToolInvocation) -> str:
    """删除一个普通文件并返回结构化结果。"""
    resource = invocation.resources.resources[0]
    try:
        invocation.context.resource_guard.delete_file(resource)
    except (OSError, ResourceAccessError) as exc:
        raise ToolExecutionError(f"删除文件失败: {exc}") from exc
    return json.dumps(
        {"path": "/".join(resource.relative_parts), "deleted": True},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def register_file_tools(
    registry: ToolRegistry,
    *,
    enable_write: bool = False,
    enable_delete: bool = False,
) -> None:
    """注册基础文件工具，写/删能力由配置显式开启。"""
    registry.register(
        ToolSpec(
            name="read_file",
            description="Read a UTF-8 text file relative to the authorized workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 1024,
                        "description": "Workspace-relative file path",
                    }
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            action=ActionType.READ,
            risk=ToolRisk.LOW,
            execution_mode=ExecutionMode.LOCAL,
            resource_resolver=_resolve_path,
            handler=_read_file,
            idempotent=True,
        )
    )
    if enable_write:
        registry.register(
            ToolSpec(
                name="write_file",
                description=(
                    "Atomically write UTF-8 text to a workspace-relative file. "
                    "The parent directory must already exist."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 1024,
                        },
                        "content": {
                            "type": "string",
                            "maxLength": 262144,
                        },
                    },
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
                action=ActionType.WRITE,
                risk=ToolRisk.MEDIUM,
                execution_mode=ExecutionMode.LOCAL,
                resource_resolver=_resolve_write_path,
                handler=_write_file,
                idempotent=False,
            )
        )
    if enable_delete:
        registry.register(
            ToolSpec(
                name="delete_file",
                description=(
                    "Delete one regular file inside the authorized workspace. "
                    "Directories and symlinks are rejected."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 1024,
                        }
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                action=ActionType.DELETE,
                risk=ToolRisk.HIGH,
                execution_mode=ExecutionMode.LOCAL,
                resource_resolver=_resolve_delete_path,
                handler=_delete_file,
                idempotent=False,
            )
        )
    registry.register(
        ToolSpec(
            name="list_directory",
            description="List entries in a directory relative to the authorized workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 1024,
                        "description": "Workspace-relative directory path",
                    }
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            action=ActionType.LIST,
            risk=ToolRisk.LOW,
            execution_mode=ExecutionMode.LOCAL,
            resource_resolver=_resolve_path,
            handler=_list_directory,
            idempotent=True,
        )
    )
