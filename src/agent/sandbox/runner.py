"""沙箱执行的统一编排层。

SandboxRunner 接收已经授权的 SandboxCommand 和 AuthorizationCeiling，负责
编译约束、解析镜像、管理工作区模式、复用任务容器、处理 Compose 依赖与
受控代理，并返回有界执行结果。它不自行判断用户是否授权，也不能绕过
PolicyCompiler 或 DockerBackend 的隔离下限。
"""

from __future__ import annotations

import difflib
import hashlib
import os
import time
from dataclasses import replace
from collections.abc import Mapping
from pathlib import Path

from agent.domain.execution import (
    AuthorizationCeiling,
    ExecutionConstraints,
    SandboxCommand,
    SandboxMount,
    WorkspaceMode,
)
from agent.security.resource_guard import ResourceGuard
from agent.utils.exceptions import (
    SandboxError,
    SandboxPolicyError,
    SandboxUnavailableError,
    TaskTimeoutError,
)
from agent.utils.logger import get_logger

from .image_manager import ImageManager
from .image_resolver import ImageResolver
from .compose import ComposeServiceRuntimeSpec
from .manager import SandboxManager
from .policy import SandboxPolicyCompiler
from .types import (
    ComposeHealthcheck,
    ComposeServiceSession,
    ComposeServiceSpec,
    SandboxResult,
    SandboxRuntimeSettings,
    SandboxSession,
    SandboxSpec,
    TaskWorkspace,
    WorkspaceChange,
    WorkspaceChangeType,
)
from .transactions import (
    ChangeBackup,
    TransactionManager,
)
from .workspace import WorkspaceManager


class SandboxRunner:
    """命令、隔离副本、Compose 服务和受控代理的协调器。"""

    def __init__(
        self,
        *,
        settings: SandboxRuntimeSettings,
        policy_compiler: SandboxPolicyCompiler,
        image_resolver: ImageResolver,
        image_manager: ImageManager,
        workspace_manager: WorkspaceManager,
        sandbox_manager: SandboxManager,
        transaction_manager: TransactionManager | None = None,
    ) -> None:
        """保存所有沙箱子组件并注册会话淘汰清理回调。"""
        self.settings = settings
        self.policy_compiler = policy_compiler
        self.image_resolver = image_resolver
        self.image_manager = image_manager
        self.workspace_manager = workspace_manager
        self.sandbox_manager = sandbox_manager
        self.transaction_manager = transaction_manager or TransactionManager(
            workspace_manager.sandboxes_root / ".transactions"
        )
        self._task_workspaces: dict[str, TaskWorkspace] = {}
        self._task_networks: dict[str, str] = {}
        self._service_sessions: dict[
            tuple[str, str], ComposeServiceSession
        ] = {}
        self._service_specs: dict[
            tuple[str, str], ComposeServiceSpec
        ] = {}
        self._managed_proxy_container_id: str | None = None
        self.logger = get_logger(
            "agent.sandbox_runner",
            instance_id=settings.instance_id,
        )
        self.sandbox_manager.set_eviction_callback(
            self._cleanup_evicted_task
        )

    def run(
        self,
        command: SandboxCommand,
        *,
        ceiling: AuthorizationCeiling,
        execution_id: str,
        labels: Mapping[str, str] | None = None,
        remaining_timeout_seconds: float | None = None,
    ) -> SandboxResult:
        """执行一个已授权的沙箱命令。

        先用 PolicyCompiler 编译最终约束并检查工作区挂载范围，再解析固定
        镜像。任务会话可复用，但每次调用仍由上层 ToolExecutor 独立授权；
        临时任务、超时或输出截断后会主动销毁会话，避免污染后续执行。
        """
        self.logger.debug(
            "sandbox_run_requested",
            execution_id=execution_id,
            command_arg_count=len(command.command),
            cwd_parts=command.cwd_relative_parts,
            label_count=len(labels or {}),
            remaining_timeout_seconds=remaining_timeout_seconds,
        )
        command_deadline: float | None = None
        if remaining_timeout_seconds is not None:
            if remaining_timeout_seconds <= 0:
                raise TaskTimeoutError("任务时间预算已耗尽")
            command_deadline = time.monotonic() + remaining_timeout_seconds
        constraints = self.policy_compiler.compile(
            ceiling=ceiling,
            demand=command.capability_demand,
            settings=self.settings,
        )
        source_root = Path(command.workspace_root).resolve()
        if str(source_root) not in constraints.allowed_mount_roots:
            raise SandboxPolicyError("工作区不在授权挂载根目录中")

        image = self.image_resolver.resolve(self.settings, source_root)
        self.logger.debug(
            "sandbox_plan_resolved",
            execution_id=execution_id,
            image=image,
            workspace_mode=constraints.workspace_mode.value,
            network_enabled=constraints.network_enabled,
            timeout_seconds=constraints.resources.timeout_seconds,
            output_bytes=constraints.resources.output_bytes,
        )
        self.image_manager.ensure_available(
            self.sandbox_manager.backend,
            image,
        )
        network_name: str | None = None
        proxy_url: str | None = None
        if constraints.network_enabled:
            # 联网命令只能使用已确认的 internal 网络，并通过受控代理出口。
            if (
                not self.settings.network_enabled
                or not self.settings.network_name
                or not self.settings.proxy_url
            ):
                raise SandboxPolicyError(
                    "启用网络执行前必须配置 internal Docker network 和代理 URL"
                )
            if not self.sandbox_manager.backend.network_is_internal(
                self.settings.network_name
            ):
                raise SandboxPolicyError(
                    "网络命令只能使用 Docker internal 网络"
                )
            network_name = self.settings.network_name
            proxy_url = self.settings.proxy_url

        effective_labels = dict(labels or {})
        effective_labels.setdefault(
            "agent.instance_id", self.settings.instance_id
        )
        task_key = effective_labels.get("agent.task_id") or execution_id
        ephemeral = "agent.task_id" not in effective_labels
        session = self.sandbox_manager.get_session(task_key)
        task_network = self._task_networks.get(task_key)
        cwd = _container_workdir(command.cwd_relative_parts)

        if session is not None:
            # 复用前必须确认镜像、约束和挂载完全一致，不能放宽旧会话边界。
            self.logger.debug(
                "sandbox_session_reused",
                execution_id=execution_id,
                task_key=task_key,
                sandbox_id=session.container_id,
            )
            _verify_session_compatibility(
                session,
                image=image,
                constraints=constraints,
                extra_mounts=command.mounts,
            )
            try:
                result = self.sandbox_manager.execute(
                    session,
                    command=command.command,
                    cwd=cwd,
                    timeout_seconds=_bounded_remaining(command_deadline),
                )
            except Exception:
                self.close_task(task_key)
                raise
            if ephemeral or result.timed_out or result.output_truncated:
                self.close_task(task_key)
            return result

        copied_workspace: Path | None = None
        if constraints.workspace_mode is WorkspaceMode.ISOLATED_COPY:
            # isolated_copy 只挂载过滤后的副本，所有修改先在副本内发生。
            copied_workspace = self.workspace_manager.create_isolated_copy(
                source_root,
                execution_id=execution_id,
                max_bytes=self.settings.max_workspace_bytes,
            )
            workspace_host_path = copied_workspace
            self._task_workspaces[task_key] = TaskWorkspace(
                task_key=task_key,
                source_root=source_root,
                copy_root=copied_workspace,
                baseline_hashes=_hash_tree(copied_workspace),
            )
            self.logger.debug(
                "isolated_workspace_created",
                execution_id=execution_id,
                task_key=task_key,
                file_count=len(
                    self._task_workspaces[task_key].baseline_hashes
                ),
            )
        elif constraints.workspace_mode is WorkspaceMode.READ_ONLY:
            workspace_host_path = source_root
        elif constraints.workspace_mode is WorkspaceMode.WORKSPACE_WRITE:
            # workspace_write 只有在 Security Manager 明确给出该模式下才会到达。
            workspace_host_path = source_root
        else:
            raise SandboxPolicyError(
                f"不支持的工作区模式: {constraints.workspace_mode.value}"
            )

        effective_labels.setdefault("agent.execution_id", execution_id)
        if not ephemeral:
            effective_labels.setdefault("agent.task_id", task_key)
        spec = SandboxSpec(
            execution_id=execution_id,
            image=image,
            container_name=f"agent-sandbox-{task_key}",
            command=("sh", "-c", "while :; do sleep 3600; done"),
            cwd=".",
            workspace_host_path=workspace_host_path,
            constraints=constraints,
            labels=effective_labels,
            extra_mounts=command.mounts,
            network_name=network_name,
            proxy_url=proxy_url,
            additional_networks=(
                (task_network,) if task_network is not None else ()
            ),
        )
        try:
            session = self.sandbox_manager.open_session(task_key, spec)
            self.logger.debug(
                "sandbox_session_created",
                execution_id=execution_id,
                task_key=task_key,
                sandbox_id=session.container_id,
                image=image,
            )
            result = self.sandbox_manager.execute(
                session,
                command=command.command,
                cwd=cwd,
                timeout_seconds=_bounded_remaining(command_deadline),
            )
        except Exception:
            # 会话创建/执行任一阶段失败都清理容器、网络和副本。
            self.close_task(task_key)
            raise
        if ephemeral or result.timed_out or result.output_truncated:
            self.close_task(task_key)
        return result

    def close_task(self, task_key: str) -> None:
        """按服务、容器、网络、工作区副本的顺序清理任务资源。"""
        self.logger.debug("task_sandbox_cleanup_started", task_key=task_key)
        self._remove_task_services(task_key)
        self.sandbox_manager.close_session(task_key)
        self._remove_task_network(task_key)
        workspace = self._task_workspaces.pop(task_key, None)
        if workspace is not None:
            self.workspace_manager.cleanup(workspace.copy_root)
        self.logger.debug("task_sandbox_cleanup_finished", task_key=task_key)

    def _cleanup_evicted_task(self, task_key: str) -> None:
        """会话被 SandboxManager 淘汰时同步清理 Runner 自己的附属资源。"""
        self._remove_task_services(task_key)
        self._remove_task_network(task_key)
        workspace = self._task_workspaces.pop(task_key, None)
        if workspace is not None:
            self.workspace_manager.cleanup(workspace.copy_root)

    def start_compose_service(
        self,
        *,
        task_key: str,
        workspace_root: Path,
        execution_id: str,
        service: ComposeServiceRuntimeSpec,
        labels: Mapping[str, str] | None = None,
    ) -> ComposeServiceSession:
        """启动或复用任务内一个已通过 ComposePlanner 检查的依赖服务。"""
        self.logger.debug(
            "compose_service_start_requested",
            task_key=task_key,
            execution_id=execution_id,
            service_name=service.name,
            image=service.image,
        )
        key = (task_key, service.name)
        existing = self._service_sessions.get(key)
        if existing is not None:
            # 同任务服务可复用，但镜像/命令/环境发生变化时必须拒绝覆盖。
            current = self._service_specs.get(key)
            if current is None or (
                current.image,
                current.command,
                current.entrypoint,
                dict(current.environment),
                current.restart_policy,
            ) != (
                service.image,
                tuple(service.command),
                tuple(service.entrypoint),
                dict(service.environment),
                service.restart_policy,
            ):
                raise SandboxPolicyError(
                    "同一任务服务已在运行且配置发生变化，请先结束任务"
                )
            return existing

        root = Path(workspace_root).resolve()
        if not root.is_dir():
            raise SandboxError("Compose 服务工作区不存在")
        network_name = self._ensure_task_network(task_key)
        sandbox_session = self.sandbox_manager.get_session(task_key)
        if sandbox_session is not None:
            self.sandbox_manager.backend.connect_container(
                sandbox_session.container_id,
                network_name,
            )
        self.image_manager.ensure_available(
            self.sandbox_manager.backend,
            service.image,
        )
        spec = self._compose_service_spec(
            task_key=task_key,
            execution_id=execution_id,
            network_name=network_name,
            service=service,
            labels=labels,
        )
        container_id = self.sandbox_manager.backend.create_service(spec)
        try:
            self.sandbox_manager.backend.start(container_id)
        except Exception:
            # 启动失败立即删除半成品容器，避免遗留服务进程。
            self.sandbox_manager.backend.remove(container_id)
            raise
        session = ComposeServiceSession(
            task_key=task_key,
            service_name=service.name,
            container_id=container_id,
            network_name=network_name,
        )
        self._service_sessions[key] = session
        self._service_specs[key] = spec
        self.logger.info(
            "compose_service_started",
            task_key=task_key,
            execution_id=execution_id,
            service_name=service.name,
            container_id=container_id,
            network_name=network_name,
        )
        return session

    def has_compose_service(
        self,
        task_key: str,
        service_name: str,
    ) -> bool:
        """判断任务内指定服务是否已经登记。"""
        return (task_key, service_name) in self._service_sessions

    def stop_compose_service(
        self,
        task_key: str,
        service_name: str,
    ) -> bool:
        """停止并删除一个任务依赖服务；不存在时返回 False。"""
        key = (task_key, service_name)
        session = self._service_sessions.pop(key, None)
        self._service_specs.pop(key, None)
        if session is None:
            return False
        self.sandbox_manager.backend.remove(session.container_id)
        return True

    def wait_compose_service_healthy(
        self,
        task_key: str,
        service_name: str,
        *,
        timeout_seconds: float,
        poll_interval_seconds: float = 0.25,
    ) -> None:
        """等待服务健康；无 healthcheck、unhealthy 或超时都明确失败。"""
        session = self._service_sessions.get((task_key, service_name))
        if session is None:
            raise SandboxError(
                f"Compose 服务未运行: {service_name}"
            )
        if timeout_seconds <= 0:
            raise SandboxError("服务健康检查时间预算已耗尽")
        deadline = time.monotonic() + timeout_seconds
        while True:
            status = self.sandbox_manager.backend.service_health(
                session.container_id
            )
            if status == "healthy":
                return
            if status == "unhealthy":
                raise SandboxError(
                    f"Compose 服务健康检查失败: {service_name}"
                )
            if status in {None, "none"}:
                raise SandboxError(
                    f"Compose 服务没有可用 healthcheck: {service_name}"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxError(
                    f"等待 Compose 服务健康超时: {service_name}"
                )
            time.sleep(min(poll_interval_seconds, remaining))

    def wait_compose_service_completed(
        self,
        task_key: str,
        service_name: str,
        *,
        timeout_seconds: float,
        poll_interval_seconds: float = 0.25,
    ) -> None:
        """等待一次性依赖服务结束，并要求退出码为 0。"""
        session = self._service_sessions.get((task_key, service_name))
        if session is None:
            raise SandboxError(
                f"Compose 服务未运行: {service_name}"
            )
        if timeout_seconds <= 0:
            raise SandboxError("服务完成等待时间预算已耗尽")
        deadline = time.monotonic() + timeout_seconds
        while True:
            status = self.sandbox_manager.backend.service_status(
                session.container_id
            )
            if status is None:
                raise SandboxError(
                    f"无法读取 Compose 服务状态: {service_name}"
                )
            if not status.running:
                if status.exit_code == 0:
                    return
                raise SandboxError(
                    f"Compose 一次性服务失败: {service_name}, "
                    f"exit_code={status.exit_code}"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxError(
                    f"等待 Compose 服务完成超时: {service_name}"
                )
            time.sleep(min(poll_interval_seconds, remaining))

    def _compose_service_spec(
        self,
        *,
        task_key: str,
        execution_id: str,
        network_name: str,
        service: ComposeServiceRuntimeSpec,
        labels: Mapping[str, str] | None,
    ) -> ComposeServiceSpec:
        """把运行规格转换为带 Agent 标签、资源和受控网络的服务规格。"""
        digest = hashlib.sha256(
            f"{self.settings.instance_id}:{task_key}:{service.name}".encode(
                "utf-8"
            )
        ).hexdigest()[:16]
        merged_labels = {
            "agent.instance_id": self.settings.instance_id,
            "agent.task_id": task_key,
            "agent.execution_id": execution_id,
            "agent.compose_service": service.name,
        }
        merged_labels.update(labels or {})
        return ComposeServiceSpec(
            execution_id=execution_id,
            service_name=service.name,
            image=service.image,
            container_name=f"agent-service-{digest}",
            network_name=network_name,
            command=tuple(service.command),
            entrypoint=tuple(service.entrypoint),
            environment=dict(service.environment),
            labels=merged_labels,
            resources=self.settings.resources,
            healthcheck=service.healthcheck,
            restart_policy=service.restart_policy,
        )

    def _ensure_task_network(self, task_key: str) -> str:
        """为任务依赖服务创建或复用带标签的 internal 网络。"""
        existing = self._task_networks.get(task_key)
        if existing is not None:
            return existing
        digest = hashlib.sha256(
            f"{self.settings.instance_id}:{task_key}".encode("utf-8")
        ).hexdigest()[:16]
        name = f"agent-compose-{digest}"
        self.sandbox_manager.backend.ensure_internal_network(
            name,
            labels={
                "agent.instance_id": self.settings.instance_id,
                "agent.task_id": task_key,
                "agent.compose_network": "true",
            },
        )
        self._task_networks[task_key] = name
        return name

    def _remove_task_services(self, task_key: str) -> None:
        """按登记顺序删除任务关联的所有 Compose 服务容器。"""
        keys = [
            key
            for key in self._service_sessions
            if key[0] == task_key
        ]
        for key in keys:
            session = self._service_sessions.pop(key)
            self._service_specs.pop(key, None)
            self.sandbox_manager.backend.remove(session.container_id)

    def _remove_task_network(self, task_key: str) -> None:
        """删除任务专用 internal 网络；仍被占用时由后端忽略错误。"""
        network = self._task_networks.pop(task_key, None)
        if network is not None:
            self.sandbox_manager.backend.remove_network(network)

    def preview_changes(
        self,
        task_key: str,
        *,
        include_diff: bool = True,
    ) -> tuple[WorkspaceChange, ...]:
        """比较隔离副本与基线哈希，生成待应用变更；不会修改宿主工作区。"""
        workspace = self._task_workspaces.get(task_key)
        if workspace is None:
            raise SandboxError("当前任务没有可应用的 isolated_copy 工作区")
        current = _hash_tree(workspace.copy_root)
        changes: list[WorkspaceChange] = []
        for path in sorted(set(workspace.baseline_hashes) | set(current)):
            old_hash = workspace.baseline_hashes.get(path)
            new_hash = current.get(path)
            if old_hash == new_hash:
                continue
            copy_file = workspace.copy_root.joinpath(*Path(path).parts)
            if old_hash is None:
                change_type = WorkspaceChangeType.ADDED
                size = copy_file.stat().st_size
            elif new_hash is None:
                change_type = WorkspaceChangeType.DELETED
                size = 0
            else:
                change_type = WorkspaceChangeType.MODIFIED
                size = copy_file.stat().st_size
            diff: str | None = None
            conflict = False
            binary = False
            if include_diff:
                diff, binary, conflict = _render_change_diff(
                    workspace,
                    path,
                    change_type,
                    old_hash=old_hash,
                )
            changes.append(
                WorkspaceChange(
                    relative_path=path,
                    change_type=change_type,
                    size=size,
                    sha256=new_hash,
                    previous_sha256=old_hash,
                    diff=diff,
                    conflict=conflict,
                    binary=binary,
                )
            )
        return tuple(changes)

    def apply_changes(
        self,
        task_key: str,
        *,
        paths: tuple[str, ...],
        resource_guard: ResourceGuard,
    ) -> tuple[WorkspaceChange, ...]:
        """把指定变更从隔离副本事务性应用到宿主工作区。

        应用前重新检测宿主文件和副本内容是否仍是预览时的版本；任何冲突
        都会拒绝覆盖。所有写入经过 ResourceGuard，失败时按备份回滚。
        """
        workspace = self._task_workspaces.get(task_key)
        if workspace is None:
            raise SandboxError("当前任务没有可应用的 isolated_copy 工作区")
        pending = {
            change.relative_path: change
            for change in self.preview_changes(
                task_key,
                include_diff=False,
            )
        }
        requested = tuple(dict.fromkeys(paths))
        if not requested:
            raise SandboxError("必须指定至少一个要应用的变更路径")
        unknown = [path for path in requested if path not in pending]
        if unknown:
            raise SandboxError(
                f"以下路径没有待应用变更: {', '.join(unknown)}"
            )
        selected = [pending[path] for path in requested]
        backups: list[ChangeBackup] = [
            _preflight_change(workspace, change)
            for change in selected
        ]

        # 先写 journal 和备份，再开始任何宿主文件修改。
        transaction = self.transaction_manager.prepare(
            task_key=task_key,
            source_root=workspace.source_root,
            changes=selected,
            backups=backups,
            resource_guard=resource_guard,
        )
        applied: list[WorkspaceChange] = []
        try:
            for change in selected:
                _apply_change(
                    workspace,
                    change,
                    resource_guard=resource_guard,
                )
                applied.append(change)
            transaction.commit()
        except Exception as exc:
            # 回滚失败时保留更明确错误，提示人工核对事务目录。
            try:
                transaction.rollback()
            except Exception as rollback_exc:
                raise SandboxError(
                    f"应用变更失败，且回滚未完全成功: {rollback_exc}"
                ) from exc
            raise SandboxError(
                f"应用变更失败，已回滚: {exc}"
            ) from exc

        baseline = dict(workspace.baseline_hashes)
        for change in applied:
            if change.change_type is WorkspaceChangeType.DELETED:
                baseline.pop(change.relative_path, None)
            else:
                assert change.sha256 is not None
                baseline[change.relative_path] = change.sha256
        self._task_workspaces[task_key] = replace(
            workspace,
            baseline_hashes=baseline,
        )
        return tuple(applied)

    def recover_transactions(self, resource_guard: ResourceGuard) -> int:
        """启动时恢复上次未完成的文件事务。"""
        return self.transaction_manager.recover_all(resource_guard)

    def ensure_managed_proxy(self) -> str | None:
        """按配置创建并启动受控 HTTPS CONNECT 代理容器。"""
        if not self.settings.managed_proxy_enabled:
            return None
        if self._managed_proxy_container_id is not None:
            return self._managed_proxy_container_id
        implementation = self.settings.managed_proxy_implementation
        if implementation not in {"command", "builtin"}:
            raise SandboxPolicyError("managed proxy implementation 非法")
        if (
            not self.settings.network_enabled
            or not self.settings.network_name
            or not self.settings.managed_proxy_image
            or not self.settings.managed_proxy_external_network
            or not self.settings.managed_proxy_allowed_domains
        ):
            raise SandboxPolicyError(
                "managed proxy 运行配置不完整"
            )
        if (
            implementation == "command"
            and not self.settings.managed_proxy_command
        ):
            raise SandboxPolicyError(
                "managed proxy command 不能为空"
            )
        if (
            implementation == "builtin"
            and self.settings.managed_proxy_command
        ):
            raise SandboxPolicyError(
                "builtin proxy 不接受自定义 command"
            )
        backend = self.sandbox_manager.backend
        if not backend.available():
            raise SandboxUnavailableError(
                "Docker backend 不可用，无法启动 managed proxy"
            )
        internal_network = self.settings.network_name
        external_network = self.settings.managed_proxy_external_network
        # 代理横跨内部与外部网络，是唯一允许连接外部网络的受控容器。
        backend.ensure_internal_network(
            internal_network,
            labels={
                "agent.instance_id": self.settings.instance_id,
                "agent.managed_proxy_network": "internal",
            },
        )
        backend.ensure_external_network(
            external_network,
            labels={
                "agent.instance_id": self.settings.instance_id,
                "agent.managed_proxy_network": "external",
            },
        )
        self.image_manager.ensure_available(
            backend,
            self.settings.managed_proxy_image,
        )
        proxy_command = (
            ("python3", "-B", "/agent-proxy/proxy_server.py")
            if implementation == "builtin"
            else tuple(self.settings.managed_proxy_command)
        )
        trusted_mounts = ()
        healthcheck = None
        if implementation == "builtin":
            proxy_script = Path(__file__).with_name("proxy_server.py")
            if not proxy_script.is_file():
                raise SandboxUnavailableError(
                    "内置代理脚本不存在"
                )
            trusted_mounts = (
                SandboxMount(
                    source=str(proxy_script),
                    target="/agent-proxy/proxy_server.py",
                    readonly=True,
                ),
            )
            healthcheck = ComposeHealthcheck(
                command=(
                    "python3 -c \"import socket; "
                    "s=socket.create_connection("
                    f"('127.0.0.1',{self.settings.managed_proxy_listen_port}),"
                    "1); s.close()\""
                ),
                interval_seconds=1.0,
                timeout_seconds=1.0,
                retries=5,
                start_period_seconds=0.0,
            )
        spec = ComposeServiceSpec(
            execution_id="managed-proxy",
            service_name=self.settings.managed_proxy_container_name,
            image=self.settings.managed_proxy_image,
            container_name=self.settings.managed_proxy_container_name,
            network_name=internal_network,
            command=proxy_command,
            environment={
                "AGENT_PROXY_ALLOWED_DOMAINS": ",".join(
                    self.settings.managed_proxy_allowed_domains
                ),
                "AGENT_PROXY_LISTEN_PORT": str(
                    self.settings.managed_proxy_listen_port
                ),
            },
            labels={
                "agent.instance_id": self.settings.instance_id,
                "agent.managed_proxy": "true",
            },
            resources=self.settings.resources,
            healthcheck=healthcheck,
            trusted_mounts=trusted_mounts,
        )
        container_id = backend.create_service(spec)
        try:
            backend.connect_container(
                container_id,
                external_network,
                allow_external=True,
            )
            backend.start(container_id)
            if healthcheck is not None:
                self._wait_managed_proxy_healthy(container_id)
        except Exception:
            # 代理启动失败时清理容器和外部网络，避免留下可连外网残留物。
            backend.remove(container_id)
            backend.remove_network(external_network)
            raise
        self._managed_proxy_container_id = container_id
        self.logger.info(
            "managed_proxy_started",
            container_id=container_id,
            implementation=implementation,
            image=self.settings.managed_proxy_image,
            internal_network=internal_network,
            external_network=external_network,
        )
        return container_id

    def _wait_managed_proxy_healthy(self, container_id: str) -> None:
        """等待内置代理监听端口健康；最多等待 10 秒。"""
        deadline = time.monotonic() + 10.0
        backend = self.sandbox_manager.backend
        while True:
            status = backend.service_health(container_id)
            if status == "healthy":
                return
            if status == "unhealthy":
                raise SandboxUnavailableError(
                    "内置代理健康检查失败"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxUnavailableError(
                    "等待内置代理就绪超时"
                )
            time.sleep(min(0.25, remaining))

    def stop_managed_proxy(self) -> None:
        """停止代理容器并尝试删除其外部网络；可重复调用。"""
        container_id = self._managed_proxy_container_id
        self._managed_proxy_container_id = None
        if container_id is not None:
            self.sandbox_manager.backend.remove(container_id)
        external = self.settings.managed_proxy_external_network
        if (
            self.settings.managed_proxy_enabled
            and external is not None
        ):
            self.sandbox_manager.backend.remove_network(external)

    def cleanup_orphans(self) -> int:
        """清理带本实例标签的遗留容器、网络和隔离工作区。"""
        backend = self.sandbox_manager.backend
        if not backend.available():
            return 0
        containers = backend.list_containers(
            label_key="agent.instance_id",
            label_value=self.settings.instance_id,
        )
        for container_id in containers:
            backend.remove(container_id)
        networks = backend.list_networks(
            label_key="agent.instance_id",
            label_value=self.settings.instance_id,
        )
        for network in networks:
            backend.remove_network(network)
        self.workspace_manager.cleanup_all()
        return len(containers) + len(networks)


def _verify_session_compatibility(
    session: SandboxSession,
    *,
    image: str,
    constraints: ExecutionConstraints,
    extra_mounts: tuple[SandboxMount, ...],
) -> None:
    """确保复用会话的镜像、约束和挂载与本次请求完全一致。"""
    if session.spec.image != image:
        raise SandboxPolicyError("同一任务沙箱不能切换镜像")
    if session.spec.constraints != constraints:
        raise SandboxPolicyError("同一任务沙箱的执行约束必须保持一致")
    if session.spec.extra_mounts != extra_mounts:
        raise SandboxPolicyError("同一任务沙箱的挂载集合必须保持一致")


def _container_workdir(parts: tuple[str, ...]) -> str:
    """把相对路径组件映射到容器内 /workspace 路径。"""
    if not parts:
        return "/workspace"
    return "/workspace/" + "/".join(parts)


def _bounded_remaining(deadline: float | None) -> float | None:
    """计算距离任务截止时间的剩余秒数；不足 1 秒拒绝启动新命令。"""
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining < 1:
        raise TaskTimeoutError("任务剩余时间不足 1 秒，拒绝启动命令")
    return remaining


def _hash_tree(root: Path) -> dict[str, str]:
    """生成隔离副本的相对路径到 SHA-256 基线映射。"""
    result: dict[str, str] = {}
    ignored = {"__pycache__", ".pytest_cache", ".mypy_cache"}
    for current_root, dirs, names in os.walk(root, followlinks=False):
        current = Path(current_root)
        for name in list(dirs):
            path = current / name
            if path.is_symlink():
                raise SandboxError(f"隔离副本包含符号链接: {path}")
        dirs[:] = [name for name in dirs if name not in ignored]
        for name in names:
            path = current / name
            if path.is_symlink() or not path.is_file():
                raise SandboxError(f"隔离副本包含非法文件: {path}")
            relative = path.relative_to(root).as_posix()
            result[relative] = _sha256_file(path)
    return result


def _preflight_change(
    workspace: TaskWorkspace,
    change: WorkspaceChange,
) -> ChangeBackup:
    """应用前检查宿主/副本文件是否仍是预览版本，并准备回滚备份。"""
    relative = Path(change.relative_path)
    if relative.is_absolute() or any(part == ".." for part in relative.parts):
        raise SandboxError("变更路径非法")
    source_path = workspace.source_root.joinpath(*relative.parts)
    copy_path = workspace.copy_root.joinpath(*relative.parts)
    if change.change_type is WorkspaceChangeType.ADDED:
        if source_path.exists() or source_path.is_symlink():
            # 新增文件若已被用户创建，绝不覆盖。
            raise SandboxError(
                f"宿主新增目标已存在，拒绝覆盖: {change.relative_path}"
            )
        if copy_path.is_symlink() or not copy_path.is_file():
            raise SandboxError("隔离副本新增文件非法")
        if copy_path.stat().st_size > 5 * 1024 * 1024:
            raise SandboxError("新增文件超过 5MiB 应用上限")
        return ChangeBackup(
            relative_path=change.relative_path,
            existed=False,
            data=None,
        )

    if source_path.is_symlink() or not source_path.is_file():
        raise SandboxError(f"宿主原文件不可安全应用: {change.relative_path}")
    if _sha256_file(source_path) != change.previous_sha256:
        # 宿主文件在预览后变化时，旧差异不再适用。
        raise SandboxError(
            f"宿主文件已变化，拒绝覆盖: {change.relative_path}"
        )
    if source_path.stat().st_size > 5 * 1024 * 1024:
        raise SandboxError("宿主备份文件超过 5MiB 应用上限")
    backup = ChangeBackup(
        relative_path=change.relative_path,
        existed=True,
        data=source_path.read_bytes(),
    )
    if change.change_type is WorkspaceChangeType.MODIFIED:
        if copy_path.is_symlink() or not copy_path.is_file():
            raise SandboxError("隔离副本修改文件非法")
        if copy_path.stat().st_size > 5 * 1024 * 1024:
            raise SandboxError("修改文件超过 5MiB 应用上限")
        if _sha256_file(copy_path) != change.sha256:
            raise SandboxError("隔离副本文件在预览后发生变化")
    return backup


def _apply_change(
    workspace: TaskWorkspace,
    change: WorkspaceChange,
    *,
    resource_guard: ResourceGuard,
) -> None:
    """通过 ResourceGuard 把单条已验证变更写入宿主工作区。"""
    if change.change_type is WorkspaceChangeType.DELETED:
        resource = resource_guard.normalize_write_target(
            change.relative_path,
            workspace_root=workspace.source_root,
        )
        resource_guard.delete_file(resource)
        return
    resource_guard.create_parent_directories(
        change.relative_path,
        workspace_root=workspace.source_root,
    )
    resource = resource_guard.normalize_write_target(
        change.relative_path,
        workspace_root=workspace.source_root,
    )
    copy_path = workspace.copy_root.joinpath(
        *Path(change.relative_path).parts
    )
    resource_guard.write_bytes(resource, copy_path.read_bytes())


def _render_change_diff(
    workspace: TaskWorkspace,
    relative_path: str,
    change_type: WorkspaceChangeType,
    *,
    old_hash: str | None,
) -> tuple[str | None, bool, bool]:
    """生成有限长度的统一 diff，并标记冲突/二进制文件。"""
    relative = Path(relative_path)
    source_file = workspace.source_root.joinpath(*relative.parts)
    copy_file = workspace.copy_root.joinpath(*relative.parts)
    conflict = False
    old_bytes = b""
    new_bytes = b""

    if change_type is WorkspaceChangeType.ADDED:
        if source_file.exists() or source_file.is_symlink():
            conflict = True
        new_bytes = copy_file.read_bytes()
    elif change_type is WorkspaceChangeType.DELETED:
        if (
            source_file.is_symlink()
            or not source_file.is_file()
            or _sha256_file(source_file) != old_hash
        ):
            conflict = True
        else:
            old_bytes = source_file.read_bytes()
    else:
        if (
            source_file.is_symlink()
            or not source_file.is_file()
            or _sha256_file(source_file) != old_hash
        ):
            conflict = True
        else:
            old_bytes = source_file.read_bytes()
        new_bytes = copy_file.read_bytes()

    if conflict:
        # 宿主状态已偏离基线，展示文本 diff 会误导用户。
        return None, False, True
    if max(len(old_bytes), len(new_bytes)) > 1024 * 1024:
        # 超过 1MiB 的文本不展开 diff，避免耗尽上下文。
        return None, False, False
    try:
        old_text = old_bytes.decode("utf-8")
        new_text = new_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None, True, False
    fromfile = (
        "/dev/null"
        if change_type is WorkspaceChangeType.ADDED
        else f"a/{relative_path}"
    )
    tofile = (
        "/dev/null"
        if change_type is WorkspaceChangeType.DELETED
        else f"b/{relative_path}"
    )
    diff = "".join(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=fromfile,
            tofile=tofile,
        )
    )
    if len(diff) > 8000:
        # 预览只用于人工确认，保留前缀即可。
        diff = diff[:8000] + "\n... [diff truncated]"
    return diff, False, False


def _sha256_file(path: Path) -> str:
    """流式计算文件哈希，供差异检测和回滚校验使用。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
