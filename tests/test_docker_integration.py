from __future__ import annotations

import os
import subprocess
from uuid import uuid4

import pytest

from agent.domain.common import SkillRuntime, ToolCall
from agent.domain.execution import (
    AuthorizationCeiling,
    CapabilityDemand,
    ResourceLimits,
    SandboxCommand,
    WorkspaceMode,
)
from agent.sandbox.compose import ComposeServiceRuntimeSpec
from agent.sandbox.backends.docker import DockerBackend
from agent.sandbox.image_manager import ImageManager, ProjectImageBuilder
from agent.sandbox.image_resolver import ImageResolver
from agent.sandbox.manager import SandboxManager
from agent.sandbox.policy import SandboxPolicyCompiler
from agent.sandbox.runner import SandboxRunner
from agent.sandbox.types import ProjectBuildSettings, SandboxRuntimeSettings
from agent.sandbox.types import ComposeHealthcheck
from agent.sandbox.workspace import WorkspaceManager
from agent.security.audit import InMemoryAuditSink
from agent.security.manager import SecurityManager
from agent.security.policy import SecurityPolicy
from agent.security.resource_guard import ResourceGuard
from agent.storage.memory import InMemoryExecutionRepository
from agent.tools.builtin import register_command_tools
from agent.tools.executor import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.spec import ToolContext


@pytest.mark.docker
def test_real_docker_sandbox_boundaries(tmp_path) -> None:
    image = os.getenv("AGENT_TEST_DOCKER_IMAGE")
    if not image:
        pytest.skip("AGENT_TEST_DOCKER_IMAGE 未设置")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "hello.txt").write_text("hello", encoding="utf-8")
    skill_dir = tmp_path / "skill_snapshot"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# demo", encoding="utf-8")

    sandbox_root = tmp_path / "sandboxes"
    guard = ResourceGuard((workspace,))
    security = SecurityManager(
        SecurityPolicy(
            allowed_roots=(workspace,),
            allow_read=True,
            allow_command=True,
            allow_workspace_write=True,
            require_command_approval=False,
        ),
        guard,
    )
    registry = ToolRegistry()
    register_command_tools(registry)
    register_command_tools(
        registry,
        workspace_write=True,
        tool_name="run_command_workspace_write",
    )
    executions = InMemoryExecutionRepository()
    backend = DockerBackend()
    settings = SandboxRuntimeSettings(
        backend="docker",
        image=image,
        default_workspace_mode=WorkspaceMode.ISOLATED_COPY,
        read_only_rootfs=True,
        no_new_privileges=True,
        cap_drop_all=True,
        resources=ResourceLimits(
            cpus=1,
            memory_mb=256,
            pids_limit=64,
            timeout_seconds=30,
            output_bytes=8192,
        ),
        max_workspace_bytes=1024 * 1024,
    )
    runner = SandboxRunner(
        settings=settings,
        policy_compiler=SandboxPolicyCompiler(),
        image_resolver=ImageResolver(),
        image_manager=ImageManager(),
        workspace_manager=WorkspaceManager(sandbox_root),
        sandbox_manager=SandboxManager(backend),
    )
    executor = ToolExecutor(
        registry=registry,
        security_manager=security,
        audit_sink=InMemoryAuditSink(),
        execution_repository=executions,
        sandbox_runner=runner,
    )
    context = ToolContext(
        workspace_root=workspace,
        resource_guard=guard,
        task_id="task-real",
        skill_snapshots={
            "demo": SkillRuntime(
                skill_id="demo",
                version="1.0.0",
                manifest_hash="test",
                snapshot_root=skill_dir,
                script_hashes={},
                scripts_allowed=False,
            )
        },
    )
    script = (
        'uid=$(id -u); echo uid=$uid; '
        '[ "$uid" -ne 0 ] && echo nonroot; '
        '[ ! -w / ] && echo rootfs_readonly; '
        "touch /workspace/.agent_write_test && echo workspace_writable; "
        "test -f /skills/demo/SKILL.md && echo skill_mounted; "
        "touch /skills/demo/created 2>/dev/null "
        "&& echo skill_writable || echo skill_readonly; "
        "command -v wget >/dev/null || { echo no_wget; exit 2; }; "
        "wget -q -T 2 -O /dev/null http://1.1.1.1 2>/dev/null "
        "&& echo network_open || echo network_blocked"
    )

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="run_command",
            arguments={
                "command": ["sh", "-c", script],
                "cwd": ".",
            },
        ),
        context,
    )

    assert result.success, result.content
    assert "nonroot" in result.content
    assert "rootfs_readonly" in result.content
    assert "workspace_writable" in result.content
    assert "skill_mounted" in result.content
    assert "skill_readonly" in result.content
    assert "network_blocked" in result.content
    assert not (workspace / ".agent_write_test").exists()
    assert not (skill_dir / "created").exists()
    workspace_copies = list(sandbox_root.glob("workspace-*"))
    assert len(workspace_copies) == 1

    first_record = executions.get(result.execution_id)
    assert first_record is not None
    assert first_record.backend_execution_id is not None

    second = executor.execute(
        ToolCall(
            id="call-2",
            name="run_command",
            arguments={
                "command": [
                    "sh",
                    "-c",
                    "test -f /workspace/.agent_write_test && echo reused",
                ],
                "cwd": ".",
            },
        ),
        context,
    )
    assert second.success, second.content
    assert "reused" in second.content
    second_record = executions.get(second.execution_id)
    assert second_record is not None
    assert (
        second_record.backend_execution_id
        == first_record.backend_execution_id
    )

    changes = runner.preview_changes("task-real")
    assert any(
        change.relative_path == ".agent_write_test"
        and change.change_type.value == "added"
        for change in changes
    )
    runner.apply_changes(
        "task-real",
        paths=(".agent_write_test",),
        resource_guard=guard,
    )
    assert (workspace / ".agent_write_test").exists()

    executor.close_task("task-real")
    assert list(sandbox_root.glob("workspace-*")) == []
    leftover = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"id={first_record.backend_execution_id}",
            "--format",
            "{{.ID}}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert leftover.stdout.strip() == ""

    write_context = ToolContext(
        workspace_root=workspace,
        resource_guard=guard,
        task_id="task-real-write",
    )
    write_result = executor.execute(
        ToolCall(
            id="call-write",
            name="run_command_workspace_write",
            arguments={
                "command": [
                    "sh",
                    "-c",
                    "echo host > /workspace/host-created.txt",
                ],
                "cwd": ".",
            },
        ),
        write_context,
    )
    assert write_result.success, write_result.content
    assert (workspace / "host-created.txt").read_text(
        encoding="utf-8"
    ).strip() == "host"
    write_record = executions.get(write_result.execution_id)
    assert write_record is not None
    executor.close_task("task-real-write")
    assert (workspace / "host-created.txt").exists()
    assert list(sandbox_root.glob("workspace-*")) == []
    write_leftover = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"id={write_record.backend_execution_id}",
            "--format",
            "{{.ID}}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert write_leftover.stdout.strip() == ""


@pytest.mark.docker
def test_real_project_image_build_is_isolated_and_registered(tmp_path) -> None:
    image = os.getenv("AGENT_TEST_DOCKER_IMAGE")
    if not image:
        pytest.skip("AGENT_TEST_DOCKER_IMAGE 未设置")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "Dockerfile").write_text(
        f"FROM {image}\nRUN echo built > /built-marker\n",
        encoding="utf-8",
    )
    (workspace / ".env").write_text("SECRET=do-not-copy", encoding="utf-8")

    backend = DockerBackend()
    resolver = ImageResolver()
    workspace_manager = WorkspaceManager(tmp_path / "sandboxes")
    builder = ProjectImageBuilder(
        backend=backend,
        workspace_manager=workspace_manager,
        image_resolver=resolver,
        settings=ProjectBuildSettings(
            dockerfile="Dockerfile",
            builder="default",
            timeout_seconds=120,
            output_bytes=65536,
            max_context_bytes=1024 * 1024,
        ),
    )
    built = builder.build(
        workspace_root=workspace,
        dockerfile="Dockerfile",
        execution_id=f"build-{uuid4().hex[:12]}",
    )
    try:
        assert built.image_id.startswith("sha256:")
        assert backend.image_exists(built.image_id)
        resolved = resolver.resolve(
            SandboxRuntimeSettings(
                backend="docker",
                image=None,
                default_workspace_mode=WorkspaceMode.ISOLATED_COPY,
                read_only_rootfs=True,
                no_new_privileges=True,
                cap_drop_all=True,
                resources=ResourceLimits(),
                max_workspace_bytes=1024 * 1024,
            ),
            workspace,
        )
        assert resolved == built.image_id
    finally:
        backend.remove_image(built.tag)
        backend.remove_image(built.image_id)


@pytest.mark.docker
def test_real_controlled_network_uses_internal_network(tmp_path) -> None:
    image = os.getenv("AGENT_TEST_DOCKER_IMAGE")
    if not image:
        pytest.skip("AGENT_TEST_DOCKER_IMAGE 未设置")

    network_name = f"agent-test-internal-{uuid4().hex[:8]}"
    subprocess.run(
        ["docker", "network", "create", "--internal", network_name],
        capture_output=True,
        text=True,
        check=True,
    )
    try:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        guard = ResourceGuard((workspace,))
        security = SecurityManager(
            SecurityPolicy(
                allowed_roots=(workspace,),
                allow_command=True,
                allow_network=True,
                require_command_approval=False,
            ),
            guard,
        )
        registry = ToolRegistry()
        register_command_tools(
            registry,
            network=True,
            tool_name="run_command_networked",
        )
        backend = DockerBackend()
        settings = SandboxRuntimeSettings(
            backend="docker",
            image=image,
            default_workspace_mode=WorkspaceMode.ISOLATED_COPY,
            read_only_rootfs=True,
            no_new_privileges=True,
            cap_drop_all=True,
            resources=ResourceLimits(
                cpus=1,
                memory_mb=256,
                pids_limit=64,
                timeout_seconds=30,
                output_bytes=8192,
            ),
            max_workspace_bytes=1024 * 1024,
            network_enabled=True,
            network_name=network_name,
            proxy_url="http://proxy.invalid:8080",
        )
        runner = SandboxRunner(
            settings=settings,
            policy_compiler=SandboxPolicyCompiler(),
            image_resolver=ImageResolver(),
            image_manager=ImageManager(),
            workspace_manager=WorkspaceManager(tmp_path / "sandboxes"),
            sandbox_manager=SandboxManager(backend),
        )
        executor = ToolExecutor(
            registry=registry,
            security_manager=security,
            audit_sink=InMemoryAuditSink(),
            execution_repository=InMemoryExecutionRepository(),
            sandbox_runner=runner,
        )
        context = ToolContext(
            workspace_root=workspace,
            resource_guard=guard,
            task_id="task-network",
        )
        script = (
            "echo proxy=$HTTP_PROXY; "
            "command -v wget >/dev/null || { echo no_wget; exit 2; }; "
            "wget -q -T 2 -O /dev/null http://1.1.1.1 2>/dev/null "
            "&& echo network_open || echo network_blocked"
        )

        result = executor.execute(
            ToolCall(
                id="call-net",
                name="run_command_networked",
                arguments={
                    "command": ["sh", "-c", script],
                    "cwd": ".",
                },
            ),
            context,
        )

        assert result.success, result.content
        assert "proxy=http://proxy.invalid:8080" in result.content
        assert "network_blocked" in result.content
        executor.close_task("task-network")
    finally:
        subprocess.run(
            ["docker", "network", "rm", network_name],
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.mark.docker
def test_real_compose_service_uses_task_network_and_cleans_up(
    tmp_path,
) -> None:
    image = os.getenv("AGENT_TEST_DOCKER_IMAGE")
    if not image:
        pytest.skip("AGENT_TEST_DOCKER_IMAGE 未设置")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backend = DockerBackend()
    settings = SandboxRuntimeSettings(
        backend="docker",
        image=image,
        default_workspace_mode=WorkspaceMode.ISOLATED_COPY,
        read_only_rootfs=True,
        no_new_privileges=True,
        cap_drop_all=True,
        resources=ResourceLimits(
            cpus=1,
            memory_mb=256,
            pids_limit=64,
            timeout_seconds=30,
            output_bytes=8192,
        ),
        max_workspace_bytes=1024 * 1024,
    )
    runner = SandboxRunner(
        settings=settings,
        policy_compiler=SandboxPolicyCompiler(),
        image_resolver=ImageResolver(),
        image_manager=ImageManager(),
        workspace_manager=WorkspaceManager(tmp_path / "sandboxes"),
        sandbox_manager=SandboxManager(backend),
    )
    service = ComposeServiceRuntimeSpec(
        name="web",
        image=image,
        command=("sh", "-c", "exec nc -lk -p 8080 -e /bin/sh"),
        entrypoint=(),
        environment={},
        healthcheck=ComposeHealthcheck(
            command="nc -z 127.0.0.1 8080",
            interval_seconds=0.2,
            timeout_seconds=1.0,
            retries=5,
            start_period_seconds=0.0,
        ),
        restart_policy="on-failure:1",
    )
    session = runner.start_compose_service(
        task_key="task-compose-real",
        workspace_root=workspace,
        execution_id="exec-compose-service",
        service=service,
    )
    migration = ComposeServiceRuntimeSpec(
        name="migrate",
        image=image,
        command=("true",),
        entrypoint=(),
        environment={},
    )
    migration_session = runner.start_compose_service(
        task_key="task-compose-real",
        workspace_root=workspace,
        execution_id="exec-compose-migration",
        service=migration,
    )
    try:
        runner.wait_compose_service_healthy(
            "task-compose-real",
            "web",
            timeout_seconds=10.0,
            poll_interval_seconds=0.2,
        )
        runner.wait_compose_service_completed(
            "task-compose-real",
            "migrate",
            timeout_seconds=10.0,
            poll_interval_seconds=0.2,
        )
        script = (
            "i=0; "
            "while [ $i -lt 20 ]; do "
            "out=$(printf 'echo compose-ok\\n' | nc -w 1 web 8080); "
            "[ -n \"$out\" ] && { echo \"$out\"; exit 0; }; "
            "i=$((i+1)); sleep 0.2; "
            "done; exit 1"
        )
        result = runner.run(
            SandboxCommand(
                command=("sh", "-c", script),
                cwd_relative_parts=(),
                workspace_root=str(workspace),
                capability_demand=CapabilityDemand(
                    requires_temporary_write=True,
                ),
            ),
            ceiling=AuthorizationCeiling(
                allowed_workspace_modes=frozenset(
                    {WorkspaceMode.ISOLATED_COPY}
                ),
                allowed_mount_roots=frozenset({str(workspace.resolve())}),
                max_resources=settings.resources,
            ),
            execution_id="exec-compose-app",
            labels={"agent.task_id": "task-compose-real"},
        )

        assert result.exit_code == 0, result.stderr
        assert "compose-ok" in result.stdout
        app_container = result.sandbox_id
    finally:
        runner.close_task("task-compose-real")

    for container_id in (
        session.container_id,
        migration_session.container_id,
        app_container,
    ):
        leftover = subprocess.run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"id={container_id}",
                "--format",
                "{{.ID}}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert leftover.stdout.strip() == ""
    network = subprocess.run(
        ["docker", "network", "inspect", session.network_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    assert network.returncode != 0


@pytest.mark.docker
def test_real_managed_proxy_connects_internal_and_external_networks(
    tmp_path,
) -> None:
    image = os.getenv("AGENT_TEST_DOCKER_IMAGE")
    if not image:
        pytest.skip("AGENT_TEST_DOCKER_IMAGE 未设置")

    suffix = uuid4().hex[:8]
    internal = f"agent-proxy-in-{suffix}"
    external = f"agent-proxy-out-{suffix}"
    container_name = f"agent-proxy-{suffix}"
    backend = DockerBackend()
    settings = SandboxRuntimeSettings(
        backend="docker",
        image=image,
        default_workspace_mode=WorkspaceMode.ISOLATED_COPY,
        read_only_rootfs=True,
        no_new_privileges=True,
        cap_drop_all=True,
        resources=ResourceLimits(
            cpus=1,
            memory_mb=128,
            pids_limit=32,
            timeout_seconds=30,
            output_bytes=4096,
        ),
        max_workspace_bytes=1024 * 1024,
        network_enabled=True,
        network_name=internal,
        proxy_url=f"http://{container_name}:8080",
        managed_proxy_enabled=True,
        managed_proxy_image=image,
        managed_proxy_external_network=external,
        managed_proxy_container_name=container_name,
        managed_proxy_command=("sleep", "30"),
        managed_proxy_allowed_domains=("example.com",),
        managed_proxy_listen_port=8080,
    )
    runner = SandboxRunner(
        settings=settings,
        policy_compiler=SandboxPolicyCompiler(),
        image_resolver=ImageResolver(),
        image_manager=ImageManager(),
        workspace_manager=WorkspaceManager(tmp_path / "sandboxes"),
        sandbox_manager=SandboxManager(backend),
    )
    proxy_id = runner.ensure_managed_proxy()
    assert proxy_id is not None
    try:
        status = backend.service_status(proxy_id)
        assert status is not None
        assert status.running is True
        networks = subprocess.run(
            [
                "docker",
                "inspect",
                "--format",
                "{{json .NetworkSettings.Networks}}",
                proxy_id,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert internal in networks.stdout
        assert external in networks.stdout
    finally:
        runner.stop_managed_proxy()
        backend.remove_network(internal)
        backend.remove_network(external)

    missing = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"id={proxy_id}",
            "--format",
            "{{.ID}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.stdout.strip() == ""


@pytest.mark.docker
def test_real_builtin_proxy_starts_when_python_image_is_available(
    tmp_path,
) -> None:
    sandbox_image = os.getenv("AGENT_TEST_DOCKER_IMAGE")
    proxy_image = os.getenv("AGENT_TEST_BUILTIN_PROXY_IMAGE")
    if not sandbox_image or not proxy_image:
        pytest.skip("需要真实代理测试镜像")

    suffix = uuid4().hex[:8]
    internal = f"agent-builtin-in-{suffix}"
    external = f"agent-builtin-out-{suffix}"
    container_name = f"agent-builtin-proxy-{suffix}"
    backend = DockerBackend()
    settings = SandboxRuntimeSettings(
        backend="docker",
        image=sandbox_image,
        default_workspace_mode=WorkspaceMode.ISOLATED_COPY,
        read_only_rootfs=True,
        no_new_privileges=True,
        cap_drop_all=True,
        resources=ResourceLimits(
            cpus=1,
            memory_mb=256,
            pids_limit=64,
            timeout_seconds=30,
            output_bytes=4096,
        ),
        max_workspace_bytes=1024 * 1024,
        network_enabled=True,
        network_name=internal,
        proxy_url=f"http://{container_name}:8080",
        managed_proxy_enabled=True,
        managed_proxy_implementation="builtin",
        managed_proxy_image=proxy_image,
        managed_proxy_external_network=external,
        managed_proxy_container_name=container_name,
        managed_proxy_command=(),
        managed_proxy_allowed_domains=("example.com",),
        managed_proxy_listen_port=8080,
    )
    runner = SandboxRunner(
        settings=settings,
        policy_compiler=SandboxPolicyCompiler(),
        image_resolver=ImageResolver(),
        image_manager=ImageManager(),
        workspace_manager=WorkspaceManager(tmp_path / "sandboxes"),
        sandbox_manager=SandboxManager(backend),
    )
    proxy_id = runner.ensure_managed_proxy()
    assert proxy_id is not None
    try:
        status = backend.service_status(proxy_id)
        assert status is not None
        assert status.running is True
    finally:
        runner.stop_managed_proxy()
        backend.remove_network(internal)
        backend.remove_network(external)
