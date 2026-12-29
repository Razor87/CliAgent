from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from agent.domain.common import ToolCall
from agent.domain.execution import (
    AuthorizationCeiling,
    CapabilityDemand,
    ExecutionConstraints,
    ResourceLimits,
    SandboxCommand,
    SandboxMount,
    WorkspaceMode,
)
from agent.sandbox.backends.base import SandboxBackend
from agent.sandbox.backends.docker import (
    build_docker_create_command,
    build_docker_service_command,
)
from agent.sandbox.compose import ComposeServiceRuntimeSpec
from agent.sandbox.image_manager import ImageManager
from agent.sandbox.image_manager import ProjectImageBuilder
from agent.sandbox.image_resolver import ImageResolver
from agent.sandbox.manager import SandboxManager
from agent.sandbox.output_collector import OutputCollector
from agent.sandbox.policy import SandboxPolicyCompiler
from agent.sandbox.runner import SandboxRunner
from agent.sandbox.types import (
    DockerExecutionResult,
    ComposeHealthcheck,
    ContainerRuntimeStatus,
    ImageBuildResult,
    SandboxRuntimeSettings,
    SandboxSpec,
    ProjectBuildSettings,
    ComposeServiceSpec,
    WorkspaceChange,
    WorkspaceChangeType,
)
from agent.sandbox.transactions import ChangeBackup, TransactionManager
from agent.sandbox.workspace import WorkspaceManager
from agent.security.audit import InMemoryAuditSink
from agent.security.manager import SecurityManager
from agent.security.policy import SecurityPolicy
from agent.security.resource_guard import ResourceGuard
from agent.security.types import (
    ActionType,
    AuthorizationRequest,
    ResourceSet,
    Subject,
)
from agent.storage.memory import InMemoryExecutionRepository
from agent.tools.builtin import register_command_tools
from agent.tools.executor import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.spec import ToolContext
from agent.utils.exceptions import (
    SandboxError,
    SandboxPolicyError,
    SandboxUnavailableError,
    TaskTimeoutError,
)


IMAGE = "python:3.12-slim@sha256:" + "a" * 64


class FakeBackend(SandboxBackend):
    def __init__(
        self,
        *,
        image_available: bool = True,
        orphan_containers: tuple[str, ...] = (),
        orphan_networks: tuple[str, ...] = (),
    ) -> None:
        self.created_spec: SandboxSpec | None = None
        self.create_count = 0
        self.start_count = 0
        self.workspace_existed = False
        self.removed: list[str] = []
        self.commands: list[tuple[bool, str, tuple[str, ...], str]] = []
        self.timeouts: list[int] = []
        self.image_available = image_available
        self.pulled: list[str] = []
        self.orphan_containers = orphan_containers
        self.orphan_networks = orphan_networks
        self.internal_networks: set[str] = set()
        self.external_networks: set[str] = set()
        self.connected: list[tuple[str, str, str | None]] = []
        self.created_services: list[object] = []
        self.removed_networks: list[str] = []
        self.service_health_status: str | None = "healthy"
        self.service_running = True
        self.service_exit_code = 0
        self.built: list[tuple[str, str, str]] = []
        self.built_context_files: list[str] = []
        self.removed_images: list[str] = []
        self.next_image_id = "sha256:" + "b" * 64
        self.network_internal = True

    def available(self) -> bool:
        return True

    def image_exists(self, image: str) -> bool:
        return self.image_available

    def pull_image(self, image: str) -> None:
        self.pulled.append(image)
        self.image_available = True

    def create(self, spec: SandboxSpec) -> str:
        self.create_count += 1
        self.created_spec = spec
        self.workspace_existed = spec.workspace_host_path.is_dir()
        return f"container-{self.create_count}"

    def start(self, container_id: str) -> None:
        self.start_count += 1

    def exec_command(
        self,
        container_id: str,
        *,
        command: tuple[str, ...],
        cwd: str,
        timeout_seconds: int,
        output_bytes: int,
    ) -> DockerExecutionResult:
        self.timeouts.append(timeout_seconds)
        self.commands.append(
            (
                self.created_spec is not None
                and self.created_spec.workspace_host_path.exists(),
                cwd,
                command,
                container_id,
            )
        )
        return DockerExecutionResult(
            exit_code=0,
            stdout=b"ok\n",
            stderr=b"",
            timed_out=False,
            output_truncated=False,
            duration_ms=5,
        )

    def remove(self, container_id: str) -> None:
        self.removed.append(container_id)

    def list_containers(
        self,
        *,
        label_key: str,
        label_value: str,
    ) -> tuple[str, ...]:
        return self.orphan_containers

    def build_image(
        self,
        *,
        context_dir: str,
        dockerfile: str,
        tag: str,
        builder: str,
        timeout_seconds: int,
        output_bytes: int,
    ) -> ImageBuildResult:
        self.built.append((context_dir, dockerfile, tag))
        context = Path(context_dir)
        self.built_context_files = sorted(
            path.relative_to(context).as_posix()
            for path in context.rglob("*")
            if path.is_file()
        )
        return ImageBuildResult(
            tag=tag,
            image_id=self.next_image_id,
            stdout="built\n",
            stderr="",
            timed_out=False,
            output_truncated=False,
            duration_ms=1,
        )

    def image_id(self, image: str) -> str | None:
        return self.next_image_id

    def remove_image(self, image: str) -> None:
        self.removed_images.append(image)

    def network_is_internal(self, name: str) -> bool:
        return self.network_internal or name in self.internal_networks

    def ensure_internal_network(
        self,
        name: str,
        *,
        labels: dict[str, str],
    ) -> None:
        self.internal_networks.add(name)

    def ensure_external_network(
        self,
        name: str,
        *,
        labels: dict[str, str],
    ) -> None:
        self.external_networks.add(name)

    def list_networks(
        self,
        *,
        label_key: str,
        label_value: str,
    ) -> tuple[str, ...]:
        return self.orphan_networks

    def remove_network(self, name: str) -> None:
        self.removed_networks.append(name)
        self.internal_networks.discard(name)
        self.external_networks.discard(name)

    def connect_container(
        self,
        container_id: str,
        network_name: str,
        *,
        alias: str | None = None,
        allow_external: bool = False,
    ) -> None:
        self.connected.append((container_id, network_name, alias))

    def create_service(self, spec) -> str:
        self.created_services.append(spec)
        return f"service-container-{len(self.created_services)}"

    def service_health(self, container_id: str) -> str | None:
        return self.service_health_status

    def service_status(self, container_id: str):
        return ContainerRuntimeStatus(
            running=self.service_running,
            exit_code=self.service_exit_code,
        )


def _settings(workspace: Path) -> SandboxRuntimeSettings:
    return SandboxRuntimeSettings(
        backend="docker",
        image=IMAGE,
        default_workspace_mode=WorkspaceMode.ISOLATED_COPY,
        read_only_rootfs=True,
        no_new_privileges=True,
        cap_drop_all=True,
        resources=ResourceLimits(
            cpus=2.0,
            memory_mb=2048,
            pids_limit=128,
            timeout_seconds=30,
            output_bytes=4096,
        ),
        max_workspace_bytes=1024 * 1024,
    )


def _ceiling(workspace: Path) -> AuthorizationCeiling:
    return AuthorizationCeiling(
        allowed_workspace_modes=frozenset({WorkspaceMode.ISOLATED_COPY}),
        network_enabled=False,
        allowed_mount_roots=frozenset({str(workspace.resolve())}),
        max_resources=ResourceLimits(
            cpus=2.0,
            memory_mb=2048,
            pids_limit=128,
            timeout_seconds=30,
            output_bytes=4096,
        ),
    )


def _runner(tmp_path: Path, backend: FakeBackend) -> tuple[SandboxRunner, WorkspaceManager]:
    workspace_manager = WorkspaceManager(tmp_path / "sandboxes")
    runner = SandboxRunner(
        settings=_settings(tmp_path),
        policy_compiler=SandboxPolicyCompiler(),
        image_resolver=ImageResolver(),
        image_manager=ImageManager(),
        workspace_manager=workspace_manager,
        sandbox_manager=SandboxManager(backend),
    )
    return runner, workspace_manager


def test_workspace_copy_filters_secrets_and_symlinks(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside.txt"
    workspace.mkdir()
    outside.write_text("secret", encoding="utf-8")
    (workspace / "app.py").write_text("print('ok')", encoding="utf-8")
    (workspace / ".env").write_text("KEY=secret", encoding="utf-8")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("x", encoding="utf-8")
    os.symlink(outside, workspace / "link.txt")

    manager = WorkspaceManager(tmp_path / "sandboxes")
    copy = manager.create_isolated_copy(
        workspace,
        execution_id="exec-1",
        max_bytes=1024 * 1024,
    )

    assert (copy / "app.py").is_file()
    assert not (copy / ".env").exists()
    assert not (copy / ".git").exists()
    assert not (copy / "link.txt").exists()
    manager.cleanup(copy)
    assert not copy.exists()


def test_output_collector_enforces_combined_limit() -> None:
    collector = OutputCollector(max_bytes=5)
    assert collector.add_stdout(b"abc")
    assert not collector.add_stderr(b"def")
    assert collector.stdout == b"abc"
    assert collector.stderr == b"de"
    assert collector.truncated


def test_runner_bounds_command_timeout_to_remaining_task_budget(
    tmp_path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "file.txt").write_text("x", encoding="utf-8")
    backend = FakeBackend()
    runner, _ = _runner(tmp_path, backend)
    command = SandboxCommand(
        command=("echo", "ok"),
        cwd_relative_parts=(),
        workspace_root=str(workspace),
        capability_demand=CapabilityDemand(
            requires_temporary_write=True,
        ),
    )

    result = runner.run(
        command,
        ceiling=_ceiling(workspace),
        execution_id="exec-budget",
        remaining_timeout_seconds=5.0,
    )

    assert result.exit_code == 0
    assert 1 <= backend.timeouts[-1] <= 5

    with pytest.raises(TaskTimeoutError, match="剩余时间"):
        runner.run(
            command,
            ceiling=_ceiling(workspace),
            execution_id="exec-too-late",
            remaining_timeout_seconds=0.5,
        )


def test_compose_service_uses_task_network_and_is_cleaned_up(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backend = FakeBackend()
    runner, _ = _runner(tmp_path, backend)
    service = ComposeServiceRuntimeSpec(
        name="dbservice",
        image=IMAGE,
        command=("sleep", "30"),
        entrypoint=(),
        environment={"APP_ENV": "test"},
    )

    session = runner.start_compose_service(
        task_key="task-compose",
        workspace_root=workspace,
        execution_id="exec-service",
        service=service,
        labels={"agent.trace_id": "trace-1"},
    )

    created = backend.created_services[0]
    assert session.container_id == "service-container-1"
    assert session.network_name in backend.internal_networks
    assert created.network_name == session.network_name
    assert created.environment == {"APP_ENV": "test"}
    assert created.labels["agent.compose_service"] == "dbservice"
    assert created.labels["agent.trace_id"] == "trace-1"
    runner.wait_compose_service_healthy(
        "task-compose",
        "dbservice",
        timeout_seconds=1.0,
        poll_interval_seconds=0.01,
    )
    backend.service_health_status = "unhealthy"
    with pytest.raises(SandboxError, match="健康检查失败"):
        runner.wait_compose_service_healthy(
            "task-compose",
            "dbservice",
            timeout_seconds=1.0,
            poll_interval_seconds=0.01,
        )
    backend.service_running = False
    backend.service_exit_code = 0
    runner.wait_compose_service_completed(
        "task-compose",
        "dbservice",
        timeout_seconds=1.0,
        poll_interval_seconds=0.01,
    )
    backend.service_exit_code = 1
    with pytest.raises(SandboxError, match="一次性服务失败"):
        runner.wait_compose_service_completed(
            "task-compose",
            "dbservice",
            timeout_seconds=1.0,
            poll_interval_seconds=0.01,
        )

    runner.close_task("task-compose")

    assert session.container_id in backend.removed
    assert session.network_name in backend.removed_networks


def test_managed_proxy_network_lifecycle(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backend = FakeBackend()
    runner, _ = _runner(tmp_path, backend)
    runner.settings = replace(
        runner.settings,
        network_enabled=True,
        network_name="agent-internal",
        proxy_url="http://agent-proxy:8080",
        managed_proxy_enabled=True,
        managed_proxy_image=IMAGE,
        managed_proxy_external_network="agent-external",
        managed_proxy_container_name="agent-proxy",
        managed_proxy_command=("serve-proxy",),
        managed_proxy_allowed_domains=("example.com",),
        managed_proxy_listen_port=8080,
    )

    container_id = runner.ensure_managed_proxy()

    assert container_id == "service-container-1"
    created = backend.created_services[0]
    assert created.container_name == "agent-proxy"
    assert created.service_name == "agent-proxy"
    assert created.network_name == "agent-internal"
    assert created.environment["AGENT_PROXY_ALLOWED_DOMAINS"] == "example.com"
    assert created.environment["AGENT_PROXY_LISTEN_PORT"] == "8080"
    assert created.labels["agent.managed_proxy"] == "true"
    assert "agent-external" in backend.external_networks
    assert ("service-container-1", "agent-external", None) in backend.connected

    runner.stop_managed_proxy()

    assert container_id in backend.removed
    assert "agent-external" in backend.removed_networks


def test_builtin_managed_proxy_mounts_trusted_script_and_healthcheck(
    tmp_path,
) -> None:
    backend = FakeBackend()
    runner, _ = _runner(tmp_path, backend)
    runner.settings = replace(
        runner.settings,
        network_enabled=True,
        network_name="agent-internal",
        proxy_url="http://agent-proxy:8080",
        managed_proxy_enabled=True,
        managed_proxy_implementation="builtin",
        managed_proxy_image=IMAGE,
        managed_proxy_external_network="agent-external",
        managed_proxy_container_name="agent-proxy",
        managed_proxy_command=(),
        managed_proxy_allowed_domains=("example.com",),
        managed_proxy_listen_port=8080,
    )

    container_id = runner.ensure_managed_proxy()

    created = backend.created_services[0]
    assert container_id == "service-container-1"
    assert created.command == (
        "python3",
        "-B",
        "/agent-proxy/proxy_server.py",
    )
    assert created.healthcheck is not None
    assert created.trusted_mounts[0].target == (
        "/agent-proxy/proxy_server.py"
    )
    assert Path(created.trusted_mounts[0].source).is_file()
    runner.stop_managed_proxy()


def test_docker_compose_service_command_enforces_isolation(
    tmp_path,
) -> None:
    trusted_script = tmp_path / "trusted-proxy.py"
    trusted_script.write_text("print('proxy')\n", encoding="utf-8")
    spec = ComposeServiceSpec(
        execution_id="exec-1",
        service_name="db",
        image=IMAGE,
        container_name="agent-service-test",
        network_name="agent-compose-test",
        command=("serve",),
        entrypoint=("sh", "-c"),
        environment={"APP_ENV": "test"},
        labels={"agent.task_id": "task-1"},
        resources=ResourceLimits(
            cpus=1.0,
            memory_mb=256,
            pids_limit=64,
        ),
        healthcheck=ComposeHealthcheck(
            command="nc -z 127.0.0.1 8080",
            interval_seconds=2.0,
            timeout_seconds=1.0,
            retries=4,
            start_period_seconds=0.5,
        ),
        restart_policy="on-failure:2",
        trusted_mounts=(
            SandboxMount(
                source=str(trusted_script),
                target="/agent-proxy/proxy_server.py",
                readonly=True,
            ),
        ),
    )

    command = build_docker_service_command(spec)
    rendered = " ".join(command)

    assert "--network agent-compose-test" in rendered
    assert "--network-alias db" in rendered
    assert "--read-only" in command
    assert "--cap-drop ALL" in rendered
    assert "--security-opt no-new-privileges" in rendered
    assert "--pids-limit 64" in rendered
    assert "--memory 256m" in rendered
    assert "--env APP_ENV=test" in rendered
    assert "--entrypoint sh" in rendered
    assert "--health-cmd nc -z 127.0.0.1 8080" in rendered
    assert "--health-interval 2s" in rendered
    assert "--health-timeout 1s" in rendered
    assert "--health-retries 4" in rendered
    assert "--health-start-period 500ms" in rendered
    assert "--restart on-failure:2" in rendered
    assert (
        f"type=bind,source={trusted_script.resolve()},"
        "target=/agent-proxy/proxy_server.py,readonly"
    ) in rendered
    assert "--privileged" not in command
    assert "--volume" not in command
    assert "--publish" not in command
    assert command[-3:] == [IMAGE, "-c", "serve"]


def test_policy_compiler_rejects_network_outside_ceiling(tmp_path) -> None:
    compiler = SandboxPolicyCompiler()
    ceiling = _ceiling(tmp_path / "workspace")
    with pytest.raises(SandboxPolicyError, match="联网"):
        compiler.compile(
            ceiling=ceiling,
            demand=CapabilityDemand(requires_network=True),
            settings=_settings(tmp_path),
        )


def test_network_command_uses_internal_network_and_proxy(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ceiling = replace(_ceiling(workspace), network_enabled=True)
    settings = replace(
        _settings(workspace),
        network_enabled=True,
        network_name="agent-internal",
        proxy_url="http://proxy.internal:8080",
    )
    constraints = SandboxPolicyCompiler().compile(
        ceiling=ceiling,
        demand=CapabilityDemand(
            requires_temporary_write=True,
            requires_network=True,
        ),
        settings=settings,
    )
    assert constraints.network_enabled is True

    backend = FakeBackend()
    backend.network_internal = False
    runner, _ = _runner(tmp_path, backend)
    runner.settings = replace(runner.settings, **{
        "network_enabled": True,
        "network_name": "agent-internal",
        "proxy_url": "http://proxy.internal:8080",
    })
    command = SandboxCommand(
        command=("echo", "network"),
        cwd_relative_parts=(),
        workspace_root=str(workspace),
        capability_demand=CapabilityDemand(
            requires_temporary_write=True,
            requires_network=True,
        ),
    )
    with pytest.raises(SandboxPolicyError, match="internal"):
        runner.run(
            command,
            ceiling=ceiling,
            execution_id="exec-network",
        )

    backend.network_internal = True
    result = runner.run(
        command,
        ceiling=ceiling,
        execution_id="exec-network",
    )
    assert result.exit_code == 0
    assert backend.created_spec is not None
    assert backend.created_spec.network_name == "agent-internal"
    assert backend.created_spec.proxy_url == "http://proxy.internal:8080"

    docker_command = build_docker_create_command(backend.created_spec)
    assert "agent-internal" in docker_command
    assert "HTTP_PROXY=http://proxy.internal:8080" in docker_command
    assert "none" not in docker_command[
        docker_command.index("--network") + 1 :
    ][:1]


def test_workspace_write_requires_policy_and_mounts_host_workspace(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("x", encoding="utf-8")
    guard = ResourceGuard((workspace,))
    resource = guard.normalize_relative(".", workspace_root=workspace)
    request = AuthorizationRequest(
        subject=Subject("agent"),
        execution_id="exec-1",
        tool_name="run_command_workspace_write",
        action=ActionType.EXECUTE,
        resources=ResourceSet((resource,)),
        arguments={"command": ["echo", "x"]},
    )

    denied = SecurityManager(
        SecurityPolicy(
            allowed_roots=(workspace,),
            allow_command=True,
            allow_workspace_write=False,
            require_command_approval=False,
        ),
        guard,
    ).authorize(request)
    with pytest.raises(SandboxPolicyError, match="不允许"):
        SandboxPolicyCompiler().compile(
            ceiling=denied.ceiling,
            demand=CapabilityDemand(requires_workspace_write=True),
            settings=_settings(workspace),
        )

    allowed = SecurityManager(
        SecurityPolicy(
            allowed_roots=(workspace,),
            allow_command=True,
            allow_workspace_write=True,
            require_command_approval=False,
        ),
        guard,
    ).authorize(request)
    constraints = SandboxPolicyCompiler().compile(
        ceiling=allowed.ceiling,
        demand=CapabilityDemand(requires_workspace_write=True),
        settings=_settings(workspace),
    )
    assert constraints.workspace_mode is WorkspaceMode.WORKSPACE_WRITE

    backend = FakeBackend()
    runner, _ = _runner(tmp_path, backend)
    runner.run(
        SandboxCommand(
            command=("touch", "/workspace/created"),
            cwd_relative_parts=(),
            workspace_root=str(workspace),
            capability_demand=CapabilityDemand(
                requires_workspace_write=True
            ),
        ),
        ceiling=allowed.ceiling,
        execution_id="exec-1",
    )
    assert backend.created_spec is not None
    assert backend.created_spec.workspace_host_path == workspace.resolve()
    assert workspace.exists()


def test_image_resolver_detects_project_profile(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    settings = replace(
        _settings(workspace),
        image=None,
        image_profiles={"python": IMAGE},
    )
    assert ImageResolver().resolve(settings, workspace) == IMAGE


def test_image_resolver_refuses_uncontrolled_project_build(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "Dockerfile").write_text("FROM alpine\n", encoding="utf-8")
    settings = replace(
        _settings(workspace),
        image=None,
        image_profiles={},
    )
    with pytest.raises(SandboxUnavailableError, match="尚未构建"):
        ImageResolver().resolve(settings, workspace)


def test_image_manager_pull_policy_and_registry_allowlist() -> None:
    backend = FakeBackend(image_available=False)
    with pytest.raises(SandboxUnavailableError, match="未预加载"):
        ImageManager().ensure_available(backend, IMAGE)

    blocked = ImageManager(
        allow_pull=True,
        allowed_registries=frozenset({"ghcr.io"}),
    )
    with pytest.raises(SandboxUnavailableError, match="Registry"):
        blocked.ensure_available(backend, IMAGE)
    assert backend.pulled == []

    allowed = ImageManager(
        allow_pull=True,
        allowed_registries=frozenset({"docker.io"}),
    )
    allowed.ensure_available(backend, IMAGE)
    assert backend.pulled == [IMAGE]


def test_project_image_builder_filters_context_and_registers_image(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "Dockerfile").write_text(
        f"FROM {IMAGE}\nCOPY app.py /app.py\n",
        encoding="utf-8",
    )
    (workspace / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (workspace / ".env").write_text("SECRET=bad", encoding="utf-8")
    backend = FakeBackend()
    resolver = ImageResolver()
    workspace_manager = WorkspaceManager(tmp_path / "sandboxes")
    builder = ProjectImageBuilder(
        backend=backend,
        workspace_manager=workspace_manager,
        image_resolver=resolver,
        settings=ProjectBuildSettings(
            dockerfile="Dockerfile",
            builder="default",
            timeout_seconds=30,
            output_bytes=4096,
            max_context_bytes=1024 * 1024,
        ),
    )

    built = builder.build(
        workspace_root=workspace,
        dockerfile="Dockerfile",
        execution_id="exec-build",
    )

    assert built.image_id.startswith("sha256:")
    assert "Dockerfile" in backend.built_context_files
    assert "app.py" in backend.built_context_files
    assert ".env" not in backend.built_context_files
    context_dir = Path(backend.built[0][0])
    assert not context_dir.exists()
    resolved = resolver.resolve(
        replace(
            _settings(workspace),
            image=None,
            image_profiles={},
        ),
        workspace,
    )
    assert resolved == built.image_id


def test_project_image_builder_rejects_unsafe_dockerfile(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "Dockerfile").write_text(
        f"FROM {IMAGE}\nRUN --security=insecure echo bad\n",
        encoding="utf-8",
    )
    backend = FakeBackend()
    builder = ProjectImageBuilder(
        backend=backend,
        workspace_manager=WorkspaceManager(tmp_path / "sandboxes"),
        image_resolver=ImageResolver(),
        settings=ProjectBuildSettings(),
    )
    with pytest.raises(SandboxError, match="禁止的构建权限"):
        builder.build(
            workspace_root=workspace,
            dockerfile="Dockerfile",
            execution_id="exec-bad",
        )
    assert backend.built == []


def test_docker_create_command_hardening(tmp_path) -> None:
    workspace = tmp_path / "copy"
    workspace.mkdir()
    skill_snapshot = tmp_path / "skill"
    skill_snapshot.mkdir()
    spec = SandboxSpec(
        execution_id="exec-1",
        image=IMAGE,
        container_name="agent-sandbox-exec-1",
        command=("echo", "hello"),
        cwd=".",
        workspace_host_path=workspace,
        constraints=ExecutionConstraints(
            workspace_mode=WorkspaceMode.ISOLATED_COPY,
            network_enabled=False,
            allowed_network_targets=frozenset(),
            allowed_mount_roots=frozenset({str(workspace)}),
            allowed_env=frozenset(),
            resources=ResourceLimits(
                cpus=2,
                memory_mb=512,
                pids_limit=64,
                timeout_seconds=10,
                output_bytes=1024,
            ),
            read_only_rootfs=True,
            run_as_non_root=True,
        ),
        labels={"agent.execution_id": "exec-1"},
        extra_mounts=(
            SandboxMount(
                source=str(skill_snapshot),
                target="/skills/code_review",
                readonly=True,
            ),
        ),
    )

    command = build_docker_create_command(spec, run_user="1000:1000")

    assert command[:2] == ["docker", "create"]
    assert ["--network", "none"] == command[
        command.index("--network") : command.index("--network") + 2
    ]
    assert "--read-only" in command
    assert ["--cap-drop", "ALL"] == command[
        command.index("--cap-drop") : command.index("--cap-drop") + 2
    ]
    assert "--security-opt" in command
    assert "no-new-privileges" in command
    assert ["--user", "1000:1000"] == command[
        command.index("--user") : command.index("--user") + 2
    ]
    assert f"type=bind,source={workspace},target=/workspace" in command
    assert "agent.execution_id=exec-1" in command
    assert (
        f"type=bind,source={skill_snapshot},target=/skills/code_review,readonly"
        in command
    )
    assert command[-3:] == [IMAGE, "echo", "hello"]


def test_sandbox_runner_uses_copy_and_cleans_container(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("x", encoding="utf-8")
    backend = FakeBackend()
    runner, workspace_manager = _runner(tmp_path, backend)
    command = SandboxCommand(
        command=("echo", "ok"),
        cwd_relative_parts=(),
        workspace_root=str(workspace),
        capability_demand=CapabilityDemand(requires_temporary_write=True),
    )

    result = runner.run(
        command,
        ceiling=_ceiling(workspace),
        execution_id="exec-1",
    )

    assert result.exit_code == 0
    assert result.stdout == "ok\n"
    assert backend.workspace_existed
    assert backend.created_spec is not None
    assert backend.created_spec.labels["agent.execution_id"] == "exec-1"
    assert backend.removed == ["container-1"]
    assert not backend.created_spec.workspace_host_path.exists()


def test_sandbox_session_is_reused_within_task_and_cleaned_at_end(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("x", encoding="utf-8")
    backend = FakeBackend()
    runner, _ = _runner(tmp_path, backend)
    ceiling = _ceiling(workspace)
    demand = CapabilityDemand(requires_temporary_write=True)

    for index in range(2):
        result = runner.run(
            SandboxCommand(
                command=("echo", str(index)),
                cwd_relative_parts=(),
                workspace_root=str(workspace),
                capability_demand=demand,
            ),
            ceiling=ceiling,
            execution_id=f"exec-{index}",
            labels={
                "agent.task_id": "task-1",
                "agent.execution_id": f"exec-{index}",
            },
        )
        assert result.exit_code == 0

    assert backend.create_count == 1
    assert backend.start_count == 1
    assert len(backend.commands) == 2
    assert backend.commands[0][0] is True
    assert backend.commands[1][0] is True
    assert backend.removed == []
    assert backend.created_spec is not None
    workspace_copy = backend.created_spec.workspace_host_path
    assert workspace_copy.exists()

    runner.close_task("task-1")
    assert backend.removed == ["container-1"]
    assert not workspace_copy.exists()


def test_isolated_changes_preview_and_safe_apply(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "modify.txt").write_text("old", encoding="utf-8")
    (workspace / "remove.txt").write_text("bye", encoding="utf-8")
    (workspace / "binary.bin").write_bytes(b"\x80\x81")
    backend = FakeBackend()
    runner, _ = _runner(tmp_path, backend)
    runner.run(
        SandboxCommand(
            command=("echo", "x"),
            cwd_relative_parts=(),
            workspace_root=str(workspace),
            capability_demand=CapabilityDemand(requires_temporary_write=True),
        ),
        ceiling=_ceiling(workspace),
        execution_id="exec-1",
        labels={
            "agent.task_id": "task-diff",
            "agent.execution_id": "exec-1",
        },
    )
    assert backend.created_spec is not None
    copy = backend.created_spec.workspace_host_path
    (copy / "modify.txt").write_text("new", encoding="utf-8")
    (copy / "added.txt").write_text("added", encoding="utf-8")
    (copy / "remove.txt").unlink()
    (copy / "binary.bin").write_bytes(b"\xff\xfe")

    preview = runner.preview_changes("task-diff")
    by_path = {change.relative_path: change for change in preview}
    assert {
        (change.relative_path, change.change_type.value)
        for change in preview
    } == {
        ("added.txt", "added"),
        ("binary.bin", "modified"),
        ("modify.txt", "modified"),
        ("remove.txt", "deleted"),
    }
    assert "+added" in (by_path["added.txt"].diff or "")
    assert "-old" in (by_path["modify.txt"].diff or "")
    assert "+new" in (by_path["modify.txt"].diff or "")
    assert "-bye" in (by_path["remove.txt"].diff or "")
    assert by_path["binary.bin"].binary is True
    assert by_path["binary.bin"].diff is None

    guard = ResourceGuard((workspace,))
    applied = runner.apply_changes(
        "task-diff",
        paths=(
            "added.txt",
            "binary.bin",
            "modify.txt",
            "remove.txt",
        ),
        resource_guard=guard,
    )
    assert len(applied) == 4
    assert (workspace / "added.txt").read_text(encoding="utf-8") == "added"
    assert (workspace / "modify.txt").read_text(encoding="utf-8") == "new"
    assert (workspace / "binary.bin").read_bytes() == b"\xff\xfe"
    assert not (workspace / "remove.txt").exists()
    assert runner.preview_changes("task-diff") == ()


def test_apply_changes_rejects_external_host_modification(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "file.txt").write_text("old", encoding="utf-8")
    backend = FakeBackend()
    runner, _ = _runner(tmp_path, backend)
    runner.run(
        SandboxCommand(
            command=("echo", "x"),
            cwd_relative_parts=(),
            workspace_root=str(workspace),
            capability_demand=CapabilityDemand(requires_temporary_write=True),
        ),
        ceiling=_ceiling(workspace),
        execution_id="exec-1",
        labels={
            "agent.task_id": "task-diff",
            "agent.execution_id": "exec-1",
        },
    )
    assert backend.created_spec is not None
    (backend.created_spec.workspace_host_path / "file.txt").write_text(
        "copy-version",
        encoding="utf-8",
    )
    (workspace / "file.txt").write_text("external-change", encoding="utf-8")
    preview = runner.preview_changes("task-diff")
    assert preview[0].conflict is True

    with pytest.raises(SandboxError, match="宿主文件已变化"):
        runner.apply_changes(
            "task-diff",
            paths=("file.txt",),
            resource_guard=ResourceGuard((workspace,)),
        )
    assert (workspace / "file.txt").read_text(
        encoding="utf-8"
    ) == "external-change"


def test_apply_changes_rolls_back_on_mid_apply_failure(tmp_path, monkeypatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "modify.txt").write_text("old", encoding="utf-8")
    backend = FakeBackend()
    runner, _ = _runner(tmp_path, backend)
    runner.run(
        SandboxCommand(
            command=("echo", "x"),
            cwd_relative_parts=(),
            workspace_root=str(workspace),
            capability_demand=CapabilityDemand(requires_temporary_write=True),
        ),
        ceiling=_ceiling(workspace),
        execution_id="exec-1",
        labels={
            "agent.task_id": "task-rollback",
            "agent.execution_id": "exec-1",
        },
    )
    assert backend.created_spec is not None
    copy = backend.created_spec.workspace_host_path
    (copy / "modify.txt").write_text("new", encoding="utf-8")
    (copy / "new1.txt").write_text("one", encoding="utf-8")
    (copy / "new2.txt").write_text("two", encoding="utf-8")

    guard = ResourceGuard((workspace,))
    original_write = guard.write_bytes

    def flaky_write(resource, data):
        if resource.canonical_path.endswith("new2.txt"):
            raise OSError("simulated write failure")
        return original_write(resource, data)

    monkeypatch.setattr(guard, "write_bytes", flaky_write)
    with pytest.raises(SandboxError, match="已回滚"):
        runner.apply_changes(
            "task-rollback",
            paths=("new1.txt", "modify.txt", "new2.txt"),
            resource_guard=guard,
        )

    assert not (workspace / "new1.txt").exists()
    assert not (workspace / "new2.txt").exists()
    assert (workspace / "modify.txt").read_text(encoding="utf-8") == "old"
    assert len(runner.preview_changes("task-rollback")) == 3


def test_crash_remnants_are_recovered_from_journal(tmp_path) -> None:
    import hashlib

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    old_file = workspace / "a.txt"
    old_file.write_text("old", encoding="utf-8")
    changes = [
        WorkspaceChange(
            relative_path="new.txt",
            change_type=WorkspaceChangeType.ADDED,
            size=3,
            sha256=hashlib.sha256(b"new").hexdigest(),
            previous_sha256=None,
        ),
        WorkspaceChange(
            relative_path="a.txt",
            change_type=WorkspaceChangeType.MODIFIED,
            size=7,
            sha256=hashlib.sha256(b"changed").hexdigest(),
            previous_sha256=hashlib.sha256(b"old").hexdigest(),
        ),
    ]
    backups = [
        ChangeBackup("new.txt", False, None),
        ChangeBackup("a.txt", True, b"old"),
    ]
    guard = ResourceGuard((workspace,))
    transactions = TransactionManager(tmp_path / "transactions")
    transactions.prepare(
        task_key="task-crash",
        source_root=workspace,
        changes=changes,
        backups=backups,
        resource_guard=guard,
    )
    # Simulate a process crash after partially applying files.
    (workspace / "new.txt").write_text("new", encoding="utf-8")
    old_file.write_text("changed", encoding="utf-8")

    recovered = TransactionManager(tmp_path / "transactions").recover_all(guard)

    assert recovered == 1
    assert not (workspace / "new.txt").exists()
    assert old_file.read_text(encoding="utf-8") == "old"
    assert list((tmp_path / "transactions").iterdir()) == []


def test_startup_orphan_cleanup_removes_container_and_stale_workspaces(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backend = FakeBackend(orphan_containers=("orphan-1", "orphan-2"))
    runner, workspace_manager = _runner(tmp_path, backend)
    stale = workspace_manager.sandboxes_root / "workspace-stale"
    stale.mkdir(parents=True)
    (stale / "file.txt").write_text("x", encoding="utf-8")

    removed_count = runner.cleanup_orphans()

    assert removed_count == 2
    assert backend.removed == ["orphan-1", "orphan-2"]
    assert not stale.exists()


def test_sandbox_pool_evicts_lru_and_cleans_workspace(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("x", encoding="utf-8")
    backend = FakeBackend()
    sandbox_root = tmp_path / "sandboxes"
    manager = SandboxManager(backend, max_active_sessions=2)
    runner = SandboxRunner(
        settings=_settings(workspace),
        policy_compiler=SandboxPolicyCompiler(),
        image_resolver=ImageResolver(),
        image_manager=ImageManager(),
        workspace_manager=WorkspaceManager(sandbox_root),
        sandbox_manager=manager,
    )
    ceiling = _ceiling(workspace)
    demand = CapabilityDemand(requires_temporary_write=True)

    for task in ("task-a", "task-b"):
        runner.run(
            SandboxCommand(
                command=("echo", task),
                cwd_relative_parts=(),
                workspace_root=str(workspace),
                capability_demand=demand,
            ),
            ceiling=ceiling,
            execution_id=f"exec-{task}",
            labels={"agent.task_id": task},
        )
        time.sleep(0.01)

    runner.run(
        SandboxCommand(
            command=("echo", "task-c"),
            cwd_relative_parts=(),
            workspace_root=str(workspace),
            capability_demand=demand,
        ),
        ceiling=ceiling,
        execution_id="exec-task-c",
        labels={"agent.task_id": "task-c"},
    )

    assert backend.removed == ["container-1"]
    assert not (sandbox_root / "workspace-exec-task-a").exists()
    assert (sandbox_root / "workspace-exec-task-b").exists()
    assert (sandbox_root / "workspace-exec-task-c").exists()
    runner.close_task("task-b")
    runner.close_task("task-c")


class BlockingBackend(FakeBackend):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self._active = 0
        self._active_lock = threading.Lock()

    def exec_command(self, container_id, *, command, cwd, timeout_seconds, output_bytes):
        with self._active_lock:
            self._active += 1
            if self._active == 2:
                self.started.set()
        try:
            self.release.wait(timeout=2)
            return super().exec_command(
                container_id,
                command=command,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                output_bytes=output_bytes,
            )
        finally:
            with self._active_lock:
                self._active -= 1


def test_sandbox_pool_never_evicts_active_sessions(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backend = BlockingBackend()
    manager = SandboxManager(backend, max_active_sessions=2)
    settings = _settings(workspace)
    ceiling = _ceiling(workspace)
    constraints = SandboxPolicyCompiler().compile(
        ceiling=ceiling,
        demand=CapabilityDemand(requires_temporary_write=True),
        settings=settings,
    )

    def spec(name: str) -> SandboxSpec:
        return SandboxSpec(
            execution_id=name,
            image=IMAGE,
            container_name=f"agent-{name}",
            command=("sh", "-c", "sleep 1"),
            cwd=".",
            workspace_host_path=workspace,
            constraints=constraints,
        )

    first = manager.open_session("a", spec("a"))
    second = manager.open_session("b", spec("b"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                manager.execute,
                first,
                command=("echo", "a"),
                cwd="/workspace",
            ),
            pool.submit(
                manager.execute,
                second,
                command=("echo", "b"),
                cwd="/workspace",
            ),
        ]
        assert backend.started.wait(timeout=2)
        with pytest.raises(SandboxUnavailableError, match="并发沙箱数量"):
            manager.open_session("c", spec("c"))
        backend.release.set()
        assert all(future.result(timeout=2).exit_code == 0 for future in futures)
    manager.close_session("a")
    manager.close_session("b")


def test_tool_executor_runs_command_in_fake_sandbox(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("x", encoding="utf-8")
    backend = FakeBackend()
    runner, _ = _runner(tmp_path, backend)
    guard = ResourceGuard((workspace,))
    security = SecurityManager(
        SecurityPolicy(
            allowed_roots=(workspace,),
            allow_read=True,
            allow_command=True,
            require_command_approval=False,
        ),
        guard,
    )
    registry = ToolRegistry()
    register_command_tools(registry)
    repository = InMemoryExecutionRepository()
    executor = ToolExecutor(
        registry=registry,
        security_manager=security,
        audit_sink=InMemoryAuditSink(),
        execution_repository=repository,
        sandbox_runner=runner,
    )
    context = ToolContext(workspace_root=workspace, resource_guard=guard)

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="run_command",
            arguments={"command": ["echo", "ok"], "cwd": "."},
        ),
        context,
    )

    assert result.success
    assert "exit_code=0" in result.content
    assert "ok" in result.content
    record = repository.get(result.execution_id)
    assert record is not None
    assert record.backend_execution_id == "container-1"
