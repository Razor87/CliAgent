"""Compose 静态检查和受控依赖服务启动工具。

inspect 工具只解析文件，绝不执行 docker compose；start 工具只允许启用
策略兼容的固定 digest 服务，要求审批，并在依赖启动失败时回滚本次新建
服务。环境变量和镜像信息不会把宿主机凭据带入容器。
"""

from __future__ import annotations

import json
from dataclasses import replace
import hashlib
from pathlib import Path
from typing import Any, Mapping

from agent.domain.execution import ExecutionMode
from agent.sandbox.compose import ComposePlanner
from agent.sandbox.runner import SandboxRunner
from agent.security.resource_guard import ResourceAccessError, ResourceGuard
from agent.security.types import ActionType, Resource, ResourceSet
from agent.tools.registry import ToolRegistry
from agent.tools.spec import (
    ToolContext,
    ToolInvocation,
    ToolRisk,
    ToolSpec,
)
from agent.utils.exceptions import SandboxError, ToolExecutionError


_COMPOSE_FILES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
)


def _resolve_workspace(
    arguments: Mapping[str, Any],
    context: ToolContext,
) -> ResourceSet:
    """解析工作区和显式 Compose 文件，必要时附带目标服务解析结果。"""
    resources = [
        context.resource_guard.normalize_relative(
            ".",
            workspace_root=context.workspace_root,
        )
    ]
    requested = arguments.get("compose_file")
    if requested is not None:
        assert isinstance(requested, str)
        file_resource = context.resource_guard.normalize_relative(
            requested,
            workspace_root=context.workspace_root,
        )
        if file_resource.resource_type != "file":
            raise ResourceAccessError("Compose 路径不是文件")
        resources.append(file_resource)
    if "service" in arguments:
        content, relative = _read_compose_resources(
            guard=context.resource_guard,
            workspace=context.workspace_root,
            root_resource=resources[0],
            requested=requested,
        )
        service_name = arguments["service"]
        assert isinstance(service_name, str)
        try:
            planner = ComposePlanner()
            if arguments.get("include_dependencies", True):
                planner.runtime_specs(
                    content,
                    compose_file=relative,
                    service_name=service_name,
                )
            else:
                planner.runtime_spec(
                    content,
                    compose_file=relative,
                    service_name=service_name,
                )
        except SandboxError as exc:
            raise ResourceAccessError(str(exc)) from exc
        file_resource = context.resource_guard.normalize_relative(
            relative,
            workspace_root=context.workspace_root,
        )
        hashed = replace(
            file_resource,
            content_hash=hashlib.sha256(
                content.encode("utf-8")
            ).hexdigest(),
        )
        resources = [resources[0], hashed]
    return ResourceSet(tuple(resources))


def _inspect_compose(invocation: ToolInvocation) -> str:
    """只读生成 Compose 静态计划，不启动容器。"""
    content, relative = _read_compose(invocation)
    plan = ComposePlanner().inspect_text(
        content,
        compose_file=relative,
    )
    return json.dumps(
        plan.as_dict(),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _read_compose(
    invocation: ToolInvocation,
) -> tuple[str, str]:
    """从已解析资源中读取 Compose 文件内容。"""
    return _read_compose_resources(
        guard=invocation.context.resource_guard,
        workspace=invocation.context.workspace_root,
        root_resource=invocation.resources.resources[0],
        requested=invocation.arguments.get("compose_file"),
    )


def _read_compose_resources(
    *,
    guard: ResourceGuard,
    workspace: Path,
    root_resource: Resource,
    requested: Any,
) -> tuple[str, str]:
    """在授权目录中找到并读取 Compose 文件，返回内容和相对路径。"""
    if requested is None:
        entries = guard.list_directory(root_resource)
        available = {
            entry["name"]
            for entry in entries
            if entry["type"] == "file"
        }
        requested = next(
            (name for name in _COMPOSE_FILES if name in available),
            None,
        )
        if requested is None:
            raise ToolExecutionError("工作区根目录未找到 Compose 文件")
    try:
        resource = guard.normalize_relative(
            requested,
            workspace_root=workspace,
        )
        if resource.resource_type != "file":
            raise ResourceAccessError("Compose 路径不是文件")
        if Path(resource.canonical_path).stat().st_size > 256 * 1024:
            raise ToolExecutionError("Compose 文件超过 256KiB 上限")
        with guard.open_regular_file(resource) as stream:
            content = stream.read(256 * 1024 + 1).decode(
                "utf-8",
                errors="strict",
            )
    except (OSError, UnicodeError, ResourceAccessError) as exc:
        raise ToolExecutionError(f"读取 Compose 文件失败: {exc}") from exc
    return content, "/".join(resource.relative_parts)


def _start_compose_service(
    invocation: ToolInvocation,
    *,
    runner: SandboxRunner,
) -> str:
    """按依赖顺序启动服务，等待健康/一次性依赖完成。"""
    task_id = invocation.context.task_id
    if not task_id:
        raise ToolExecutionError("启动服务缺少 task_id")
    if not invocation.execution_id:
        raise ToolExecutionError("启动服务缺少 Execution ID")
    service_name = invocation.arguments["service"]
    assert isinstance(service_name, str)
    content, relative = _read_compose(invocation)
    include_dependencies = invocation.arguments.get(
        "include_dependencies",
        True,
    )
    assert isinstance(include_dependencies, bool)
    planner = ComposePlanner()
    try:
        services = (
            planner.runtime_specs(
                content,
                compose_file=relative,
                service_name=service_name,
            )
            if include_dependencies
            else (
                planner.runtime_spec(
                    content,
                    compose_file=relative,
                    service_name=service_name,
                ),
            )
        )
    except SandboxError as exc:
        raise ToolExecutionError(str(exc)) from exc
    labels = {
        key: value
        for key, value in {
            "agent.conversation_id": invocation.context.conversation_id,
            "agent.trace_id": invocation.context.trace_id,
        }.items()
        if value
    }
    sessions = []
    newly_started: list[str] = []
    required_healthy = {
        dependency.name
        for service in services
        for dependency in service.dependencies
        if dependency.condition == "service_healthy"
    }
    required_completed = {
        dependency.name
        for service in services
        for dependency in service.dependencies
        if dependency.condition == "service_completed_successfully"
    }
    try:
        for service in services:
            already_running = runner.has_compose_service(
                task_id,
                service.name,
            )
            session = runner.start_compose_service(
                task_key=task_id,
                workspace_root=invocation.context.workspace_root,
                execution_id=invocation.execution_id,
                service=service,
                labels=labels,
            )
            if not already_running:
                newly_started.append(service.name)
            sessions.append(session)
            if service.name in required_healthy:
                healthcheck = service.healthcheck
                if healthcheck is None:
                    raise ToolExecutionError(
                        f"服务缺少 healthcheck: {service.name}"
                    )
                wait_seconds = (
                    healthcheck.start_period_seconds
                    + healthcheck.timeout_seconds
                    + healthcheck.interval_seconds
                    * healthcheck.retries
                )
                if invocation.context.task_budget is not None:
                    remaining = (
                        invocation.context.task_budget.remaining_seconds()
                    )
                    if remaining is not None:
                        wait_seconds = min(wait_seconds, remaining)
                runner.wait_compose_service_healthy(
                    task_id,
                    service.name,
                    timeout_seconds=wait_seconds,
                )
            if service.name in required_completed:
                wait_seconds = 300.0
                if invocation.context.task_budget is not None:
                    remaining = (
                        invocation.context.task_budget.remaining_seconds()
                    )
                    if remaining is not None:
                        wait_seconds = min(wait_seconds, remaining)
                runner.wait_compose_service_completed(
                    task_id,
                    service.name,
                    timeout_seconds=wait_seconds,
                )
    except Exception:
        # 只回滚本轮新建服务，不误删任务之前已复用的服务。
        for service_name_to_stop in reversed(newly_started):
            runner.stop_compose_service(task_id, service_name_to_stop)
        raise
    return json.dumps(
        {
            "network": sessions[-1].network_name,
            "services": [
                {
                    "service": session.service_name,
                    "container_id": session.container_id,
                }
                for session in sessions
            ],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def register_compose_tools(
    registry: ToolRegistry,
    *,
    runner: SandboxRunner | None = None,
    enable_start: bool = False,
) -> None:
    """注册 Compose 检查工具，并在配置允许时注册需审批的启动工具。"""
    registry.register(
        ToolSpec(
            name="inspect_project_compose",
            description=(
                "Inspect a workspace Compose file and produce a policy plan "
                "without starting containers."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "compose_file": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 1024,
                    }
                },
                "additionalProperties": False,
            },
            action=ActionType.READ,
            risk=ToolRisk.MEDIUM,
            execution_mode=ExecutionMode.LOCAL,
            resource_resolver=_resolve_workspace,
            handler=_inspect_compose,
            idempotent=True,
        )
    )
    if enable_start and runner is not None:
        registry.register(
            ToolSpec(
                name="start_project_service",
                description=(
                    "Start one policy-compatible Compose service in a "
                    "restricted task-scoped internal Docker network."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "service": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 64,
                        },
                        "compose_file": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 1024,
                    },
                    "include_dependencies": {"type": "boolean"},
                    },
                    "required": ["service"],
                    "additionalProperties": False,
                },
                action=ActionType.EXECUTE,
                risk=ToolRisk.HIGH,
                execution_mode=ExecutionMode.LOCAL,
                resource_resolver=_resolve_workspace,
                handler=lambda invocation: _start_compose_service(
                    invocation,
                    runner=runner,
                ),
                idempotent=False,
                requires_approval=True,
            )
        )
