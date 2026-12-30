"""沙箱基础设施的数据类型。

这些对象描述容器规格、Compose 服务计划、会话和命令结果。跨模块共享的
WorkspaceMode 等安全约束定义在 domain.execution，本模块不复制它们。
"""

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
    """启动时冻结的沙箱运行规格和生命周期参数。"""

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
    """创建一个任务容器所需的完整、已授权规格。"""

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
    """Compose 服务依赖及其启动条件。"""

    name: str
    condition: str = "service_started"


@dataclass(frozen=True, slots=True)
class ComposeHealthcheck:
    """受限 Compose 健康检查参数。"""

    command: str
    interval_seconds: float = 30.0
    timeout_seconds: float = 30.0
    retries: int = 3
    start_period_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class ComposeServiceSpec:
    """经过静态检查后允许创建的单个受控依赖服务。"""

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
    """任务内复用的 Compose 依赖容器及所属网络。"""

    task_key: str
    service_name: str
    container_id: str
    network_name: str


@dataclass(frozen=True, slots=True)
class ContainerRuntimeStatus:
    """容器当前运行状态和可选退出码。"""

    running: bool
    exit_code: int | None = None


@dataclass(frozen=True, slots=True)
class SandboxSession:
    """任务级容器会话；复用会话不等于复用单次工具授权。"""

    task_key: str
    container_id: str
    spec: SandboxSpec
    created_at: float = field(default_factory=time.monotonic)
    last_used_at: float = field(default_factory=time.monotonic)


class WorkspaceChangeType(str, Enum):
    """隔离副本相对源工作区的文件变化类型。"""

    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class WorkspaceChange:
    """一条文件差异及其冲突/二进制标记。"""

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
    """任务隔离副本根目录及基线哈希。"""

    task_key: str
    source_root: Path
    copy_root: Path
    baseline_hashes: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class DockerExecutionResult:
    """Docker 后端返回的原始字节结果。"""

    exit_code: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool
    output_truncated: bool
    duration_ms: int


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """解码后的沙箱命令结果，供 Tool Executor 和 OutputGuard 使用。"""

    sandbox_id: str
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    output_truncated: bool
    duration_ms: int


@dataclass(frozen=True, slots=True)
class ImageBuildResult:
    """受控镜像构建结果。"""

    tag: str
    image_id: str
    stdout: str
    stderr: str
    timed_out: bool
    output_truncated: bool
    duration_ms: int


@dataclass(frozen=True, slots=True)
class ProjectBuildSettings:
    """项目镜像构建限制和默认 Dockerfile 路径。"""

    dockerfile: str = "Dockerfile"
    builder: str = "default"
    timeout_seconds: int = 600
    output_bytes: int = 65536
    max_context_bytes: int = 100 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class BuiltImage:
    """构建完成并注册到 ImageResolver 的镜像。"""

    tag: str
    image_id: str
    output: str
    duration_ms: int
