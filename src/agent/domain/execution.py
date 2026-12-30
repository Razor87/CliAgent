"""执行授权、沙箱约束和执行状态机使用的领域类型。

本模块是跨 Security、Tools 和 Sandbox 的共享契约。尤其重要的是：
ExecutionRecord 的状态只能按照 ALLOWED_TRANSITIONS 前进；WorkspaceMode
只在这里定义，其他模块不得复制一套同名枚举。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import threading
import time
from typing import Mapping


class ExecutionMode(str, Enum):
    """工具实际执行所在的位置。"""

    LOCAL = "local"
    SANDBOX = "sandbox"
    REMOTE = "remote"


class WorkspaceMode(str, Enum):
    """任务对工作区文件的访问方式。"""

    READ_ONLY = "read_only"
    ISOLATED_COPY = "isolated_copy"
    WORKSPACE_WRITE = "workspace_write"


class ExecutionStatus(str, Enum):
    """执行记录从预留到终态的状态集合。"""

    PENDING = "pending"
    AUTHORIZED = "authorized"
    EXECUTING = "executing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    DENIED = "denied"
    CANCELLED = "cancelled"


INACTIVE_EXECUTION_STATUSES = frozenset(
    {
        ExecutionStatus.SUCCEEDED,
        ExecutionStatus.FAILED,
        ExecutionStatus.UNKNOWN,
        ExecutionStatus.DENIED,
        ExecutionStatus.CANCELLED,
    }
)


class CancellationToken:
    """线程安全的取消标记，跨 AgentLoop、工具和沙箱共享。"""

    def __init__(self) -> None:
        """创建一个尚未取消的标记。"""
        self._event = threading.Event()

    def cancel(self) -> None:
        """设置为已取消；该操作是幂等的。"""
        self._event.set()

    def is_cancelled(self) -> bool:
        """返回当前是否已请求取消。"""
        return self._event.is_set()


@dataclass(frozen=True, slots=True)
class TaskBudget:
    """任务截止时间和取消标记；单调时钟用于避免系统时钟跳变。"""

    deadline_monotonic: float | None = None
    cancellation: CancellationToken = field(
        default_factory=CancellationToken,
        compare=False,
        repr=False,
    )

    def remaining_seconds(
        self,
        *,
        now: float | None = None,
    ) -> float | None:
        """返回剩余秒数；无截止时间时返回 None，过期后最低为 0。"""
        if self.deadline_monotonic is None:
            return None
        current = time.monotonic() if now is None else now
        return max(0.0, self.deadline_monotonic - current)

    def is_expired(self, *, now: float | None = None) -> bool:
        """判断任务是否已超过截止时间。"""
        remaining = self.remaining_seconds(now=now)
        return remaining is not None and remaining <= 0

    @property
    def is_cancelled(self) -> bool:
        """判断调用方是否已主动取消任务。"""
        return self.cancellation.is_cancelled()


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    """一次执行允许使用的资源上限；None 表示未声明限制。"""

    cpus: float | None = None
    memory_mb: int | None = None
    pids_limit: int | None = None
    timeout_seconds: int | None = None
    output_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class CapabilityDemand:
    """工具声明完成动作所需的最小权限和资源。"""

    requires_network: bool = False
    requires_workspace_write: bool = False
    requires_temporary_write: bool = False
    required_env: frozenset[str] = frozenset()
    minimum_resources: ResourceLimits = field(default_factory=ResourceLimits)


@dataclass(frozen=True, slots=True)
class AuthorizationCeiling:
    """Security Manager 给出的不可放宽授权上限。"""

    allowed_workspace_modes: frozenset[WorkspaceMode]
    network_enabled: bool = False
    allowed_network_targets: frozenset[str] = frozenset()
    allowed_mount_roots: frozenset[str] = frozenset()
    allowed_env: frozenset[str] = frozenset()
    max_resources: ResourceLimits = field(default_factory=ResourceLimits)
    read_only_rootfs: bool = True
    run_as_non_root: bool = True


@dataclass(frozen=True, slots=True)
class ExecutionConstraints:
    """经过编译后交给执行后端落实的最终安全约束。"""

    workspace_mode: WorkspaceMode
    network_enabled: bool
    allowed_network_targets: frozenset[str]
    allowed_mount_roots: frozenset[str]
    allowed_env: frozenset[str]
    resources: ResourceLimits
    read_only_rootfs: bool
    run_as_non_root: bool


@dataclass(frozen=True, slots=True)
class SandboxMount:
    """容器挂载映射；默认以只读方式暴露宿主机目录。"""

    source: str
    target: str
    readonly: bool = True


@dataclass(frozen=True, slots=True)
class SandboxCommand:
    """送入 SandboxRunner 的受控命令执行请求。"""

    command: tuple[str, ...]
    cwd_relative_parts: tuple[str, ...]
    workspace_root: str
    capability_demand: CapabilityDemand = field(
        default_factory=CapabilityDemand
    )
    mounts: tuple[SandboxMount, ...] = ()


@dataclass(frozen=True, slots=True)
class ExecutionRecord:
    """持久化的工具执行事实。

    `backend_execution_id` 和 `backend_labels` 用于崩溃后找回外部资源；
    `owner_instance_id` 与租约信息用于运行实例失效后的恢复判断。
    """

    execution_id: str
    tool_name: str
    status: ExecutionStatus
    task_id: str | None = None
    conversation_id: str | None = None
    approval_id: str | None = None
    logical_call_id: str | None = None
    model_tool_call_id: str | None = None
    idempotency_key: str | None = None
    backend_type: str = "local"
    backend_execution_id: str | None = None
    backend_labels: Mapping[str, str] = field(default_factory=dict)
    error: str | None = None
    result_summary: str | None = None
    owner_instance_id: str | None = None
    lease_expires_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


ALLOWED_TRANSITIONS: Mapping[
    ExecutionStatus, frozenset[ExecutionStatus]
] = {
    # PENDING 只允许进入授权结果或取消；未授权动作绝不能直接进入 EXECUTING。
    ExecutionStatus.PENDING: frozenset(
        {
            ExecutionStatus.AUTHORIZED,
            ExecutionStatus.DENIED,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.AUTHORIZED: frozenset(
        {
            ExecutionStatus.EXECUTING,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.EXECUTING: frozenset(
        {
            ExecutionStatus.SUCCEEDED,
            ExecutionStatus.FAILED,
            ExecutionStatus.UNKNOWN,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.UNKNOWN: frozenset(
        {
            ExecutionStatus.SUCCEEDED,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
        }
    ),
}


def validate_transition(
    current: ExecutionStatus, target: ExecutionStatus
) -> None:
    """拒绝任何不在白名单中的状态转换。

    状态机只能向前推进；读取恢复时允许从 UNKNOWN 收敛到明确结果，但
    不允许把终态重新改回执行中。
    """
    if target not in ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise ValueError(
            f"非法状态转换: {current.value} -> {target.value}"
        )
