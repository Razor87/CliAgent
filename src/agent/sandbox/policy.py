"""把授权上限、工具能力需求和沙箱默认值编译为最终执行约束。

编译阶段只能收紧限制，不能放宽 Security Manager 给出的 ceiling。
工具要求超过授权上限时直接抛出 SandboxPolicyError，实现 fail closed。
"""

from __future__ import annotations

from agent.domain.execution import (
    AuthorizationCeiling,
    CapabilityDemand,
    ExecutionConstraints,
    ResourceLimits,
    WorkspaceMode,
)
from agent.utils.exceptions import SandboxPolicyError

from .types import SandboxRuntimeSettings


class SandboxPolicyCompiler:
    """沙箱约束编译器；Docker Backend 不自行合并安全策略。"""

    def compile(
        self,
        *,
        ceiling: AuthorizationCeiling,
        demand: CapabilityDemand,
        settings: SandboxRuntimeSettings,
    ) -> ExecutionConstraints:
        """校验需求是否在授权上限内，并生成最终约束。

        网络只在上限允许且工具确实需要时开启；工作区模式由工具最小写入
        需求确定；资源取授权、默认和需求三者中的安全可行上界。
        """
        if demand.requires_network and not ceiling.network_enabled:
            raise SandboxPolicyError("工具要求联网，但授权上限禁止联网")

        allowed = set(ceiling.allowed_workspace_modes)
        if demand.requires_workspace_write:
            required_mode = WorkspaceMode.WORKSPACE_WRITE
        elif demand.requires_temporary_write:
            required_mode = WorkspaceMode.ISOLATED_COPY
        else:
            required_mode = WorkspaceMode.READ_ONLY
        if required_mode not in allowed:
            raise SandboxPolicyError(
                f"授权上限不允许所需工作区模式: {required_mode.value}"
            )
        resources = _compile_resources(
            ceiling.max_resources,
            demand.minimum_resources,
            settings.resources,
        )
        return ExecutionConstraints(
            workspace_mode=required_mode,
            network_enabled=ceiling.network_enabled and demand.requires_network,
            allowed_network_targets=ceiling.allowed_network_targets,
            allowed_mount_roots=ceiling.allowed_mount_roots,
            allowed_env=ceiling.allowed_env.intersection(demand.required_env),
            resources=resources,
            read_only_rootfs=ceiling.read_only_rootfs or settings.read_only_rootfs,
            run_as_non_root=ceiling.run_as_non_root,
        )


def _compile_resources(
    ceiling: ResourceLimits,
    required: ResourceLimits,
    defaults: ResourceLimits,
) -> ResourceLimits:
    """编译全部资源维度，任一维度需求超限都会拒绝。"""
    cpus = _compile_limit("cpus", ceiling.cpus, required.cpus, defaults.cpus)
    memory = _compile_limit(
        "memory_mb", ceiling.memory_mb, required.memory_mb, defaults.memory_mb
    )
    pids = _compile_limit(
        "pids_limit",
        ceiling.pids_limit,
        required.pids_limit,
        defaults.pids_limit,
    )
    timeout = _compile_limit(
        "timeout_seconds",
        ceiling.timeout_seconds,
        required.timeout_seconds,
        defaults.timeout_seconds,
    )
    output = _compile_limit(
        "output_bytes",
        ceiling.output_bytes,
        required.output_bytes,
        defaults.output_bytes,
    )
    return ResourceLimits(
        cpus=cpus,
        memory_mb=memory,
        pids_limit=pids,
        timeout_seconds=timeout,
        output_bytes=output,
    )


def _compile_limit(
    name: str,
    ceiling: float | int | None,
    required: float | int | None,
    default: float | int | None,
) -> float | int | None:
    """对单个资源维度执行“需求 <= 上限，最终取更严格值”的规则。"""
    if ceiling is not None and required is not None and required > ceiling:
        raise SandboxPolicyError(
            f"必需资源 {name}={required} 超过授权上限 {ceiling}"
        )
    caps = [value for value in (ceiling, default) if value is not None]
    if not caps:
        if required is not None:
            return required
        return None
    effective = min(caps)
    if required is not None and effective < required:
        raise SandboxPolicyError(
            f"最终资源上限 {name}={effective} 低于必需值 {required}"
        )
    return effective
