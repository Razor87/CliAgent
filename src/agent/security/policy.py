"""可由 YAML 配置构造的安全策略值对象。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agent.domain.execution import ResourceLimits


@dataclass(frozen=True, slots=True)
class SecurityPolicy:
    """本地文件、命令、网络和审批的静态策略。

    该对象只描述“允许什么”；具体动作是否越过工作区边界仍由
    ResourceGuard 和 SecurityManager 在每次调用时验证。
    """

    allowed_roots: tuple[Path, ...]
    allow_read: bool = True
    allow_write: bool = False
    allow_delete: bool = False
    require_delete_approval: bool = True
    allow_command: bool = False
    allow_workspace_write: bool = False
    allow_network: bool = False
    require_command_approval: bool = True
    approval_expire_after_seconds: int = 300
    command_max_resources: ResourceLimits = ResourceLimits(
        cpus=2.0,
        memory_mb=2048,
        pids_limit=128,
        timeout_seconds=300,
        output_bytes=65536,
    )
    default_effect: str = "deny"

    def __post_init__(self) -> None:
        """禁止放宽默认策略，并在启动阶段规范化所有允许根目录。"""
        if self.default_effect != "deny":
            raise ValueError("当前阶段只允许 default_effect=deny")
        if not self.allowed_roots:
            raise ValueError("必须显式配置至少一个 allowed_root")
        if self.approval_expire_after_seconds <= 0:
            raise ValueError("approval_expire_after_seconds 必须大于 0")
        canonical: list[Path] = []
        for root in self.allowed_roots:
            resolved = Path(root).resolve()
            if not resolved.is_dir():
                raise ValueError(f"allowed_root 不是目录: {root}")
            canonical.append(resolved)
        object.__setattr__(self, "allowed_roots", tuple(canonical))

    @property
    def primary_root(self) -> Path:
        """返回默认工作区根目录，用于构造本地工具上下文。"""
        return self.allowed_roots[0]
