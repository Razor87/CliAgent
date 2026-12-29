from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import threading
import time
from typing import Mapping


class ExecutionMode(str, Enum):
    LOCAL = "local"
    SANDBOX = "sandbox"
    REMOTE = "remote"


class WorkspaceMode(str, Enum):
    READ_ONLY = "read_only"
    ISOLATED_COPY = "isolated_copy"
    WORKSPACE_WRITE = "workspace_write"


class ExecutionStatus(str, Enum):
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
    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()


@dataclass(frozen=True, slots=True)
class TaskBudget:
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
        if self.deadline_monotonic is None:
            return None
        current = time.monotonic() if now is None else now
        return max(0.0, self.deadline_monotonic - current)

    def is_expired(self, *, now: float | None = None) -> bool:
        remaining = self.remaining_seconds(now=now)
        return remaining is not None and remaining <= 0

    @property
    def is_cancelled(self) -> bool:
        return self.cancellation.is_cancelled()


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    cpus: float | None = None
    memory_mb: int | None = None
    pids_limit: int | None = None
    timeout_seconds: int | None = None
    output_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class CapabilityDemand:
    requires_network: bool = False
    requires_workspace_write: bool = False
    requires_temporary_write: bool = False
    required_env: frozenset[str] = frozenset()
    minimum_resources: ResourceLimits = field(default_factory=ResourceLimits)


@dataclass(frozen=True, slots=True)
class AuthorizationCeiling:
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
    source: str
    target: str
    readonly: bool = True


@dataclass(frozen=True, slots=True)
class SandboxCommand:
    command: tuple[str, ...]
    cwd_relative_parts: tuple[str, ...]
    workspace_root: str
    capability_demand: CapabilityDemand = field(
        default_factory=CapabilityDemand
    )
    mounts: tuple[SandboxMount, ...] = ()


@dataclass(frozen=True, slots=True)
class ExecutionRecord:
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
    if target not in ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise ValueError(
            f"非法状态转换: {current.value} -> {target.value}"
        )
