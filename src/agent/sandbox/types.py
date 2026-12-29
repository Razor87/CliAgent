from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import time
from typing import Mapping

from agent.domain.execution import (
    ExecutionConstraints,
    ResourceLimits,
    SandboxMount,
    WorkspaceMode,
)


@dataclass(frozen=True, slots=True)
class SandboxRuntimeSettings:
    backend: str
    image: str | None
    default_workspace_mode: WorkspaceMode
    read_only_rootfs: bool
    no_new_privileges: bool
    cap_drop_all: bool
    resources: ResourceLimits
    max_workspace_bytes: int
    max_session_seconds: int = 3600
    idle_timeout_seconds: int = 1800
    max_active_sessions: int = 4
    image_profiles: Mapping[str, str] = field(default_factory=dict)
    allow_pull: bool = False
    allowed_registries: frozenset[str] = field(
        default_factory=lambda: frozenset({"docker.io"})
    )
    instance_id: str = "default"
    network_enabled: bool = False
    network_name: str | None = None
    proxy_url: str | None = None
    managed_proxy_enabled: bool = False
    managed_proxy_implementation: str = "command"
    managed_proxy_image: str | None = None
    managed_proxy_external_network: str | None = None
    managed_proxy_container_name: str = "agent-proxy"
    managed_proxy_command: tuple[str, ...] = ()
    managed_proxy_allowed_domains: tuple[str, ...] = ()
    managed_proxy_listen_port: int = 8080


@dataclass(frozen=True, slots=True)
class SandboxSpec:
    execution_id: str
    image: str
    container_name: str
    command: tuple[str, ...]
    cwd: str
    workspace_host_path: Path
    constraints: ExecutionConstraints
    labels: Mapping[str, str] = field(default_factory=dict)
    extra_mounts: tuple[SandboxMount, ...] = ()
    network_name: str | None = None
    proxy_url: str | None = None
    additional_networks: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ComposeDependency:
    name: str
    condition: str = "service_started"


@dataclass(frozen=True, slots=True)
class ComposeHealthcheck:
    command: str
    interval_seconds: float = 30.0
    timeout_seconds: float = 30.0
    retries: int = 3
    start_period_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class ComposeServiceSpec:
    execution_id: str
    service_name: str
    image: str
    container_name: str
    network_name: str
    command: tuple[str, ...] = ()
    entrypoint: tuple[str, ...] = ()
    environment: Mapping[str, str] = field(default_factory=dict)
    labels: Mapping[str, str] = field(default_factory=dict)
    resources: ResourceLimits = field(default_factory=ResourceLimits)
    healthcheck: ComposeHealthcheck | None = None
    restart_policy: str | None = None
    trusted_mounts: tuple[SandboxMount, ...] = ()


@dataclass(frozen=True, slots=True)
class ComposeServiceSession:
    task_key: str
    service_name: str
    container_id: str
    network_name: str


@dataclass(frozen=True, slots=True)
class ContainerRuntimeStatus:
    running: bool
    exit_code: int | None = None


@dataclass(frozen=True, slots=True)
class SandboxSession:
    task_key: str
    container_id: str
    spec: SandboxSpec
    created_at: float = field(default_factory=time.monotonic)
    last_used_at: float = field(default_factory=time.monotonic)


class WorkspaceChangeType(str, Enum):
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class WorkspaceChange:
    relative_path: str
    change_type: WorkspaceChangeType
    size: int
    sha256: str | None = None
    previous_sha256: str | None = None
    diff: str | None = None
    conflict: bool = False
    binary: bool = False


@dataclass(frozen=True, slots=True)
class TaskWorkspace:
    task_key: str
    source_root: Path
    copy_root: Path
    baseline_hashes: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class DockerExecutionResult:
    exit_code: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool
    output_truncated: bool
    duration_ms: int


@dataclass(frozen=True, slots=True)
class SandboxResult:
    sandbox_id: str
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    output_truncated: bool
    duration_ms: int


@dataclass(frozen=True, slots=True)
class ImageBuildResult:
    tag: str
    image_id: str
    stdout: str
    stderr: str
    timed_out: bool
    output_truncated: bool
    duration_ms: int


@dataclass(frozen=True, slots=True)
class ProjectBuildSettings:
    dockerfile: str = "Dockerfile"
    builder: str = "default"
    timeout_seconds: int = 600
    output_bytes: int = 65536
    max_context_bytes: int = 100 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class BuiltImage:
    tag: str
    image_id: str
    output: str
    duration_ms: int
