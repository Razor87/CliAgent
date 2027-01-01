"""应用组合根：从配置构建并连接所有运行时模块。

本模块是唯一负责装配依赖的地方：配置加载、SQLite 仓储、安全策略、
工具注册、沙箱 Runner、启动恢复和单实例生命周期都在这里完成。
上层 AgentRuntime 只从 ApplicationContainer 获取 Agent，不自行创建安全
或存储对象；CLI/TUI/GUI 再共享同一个运行时，从而保证所有执行路径经过
同一安全边界。
"""

from __future__ import annotations

import os
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from agent.adapters.base import DeltaCallback, ModelAdapter
from agent.config.config_loader import (
    AppConfig,
    DEFAULT_CONFIG_DIR,
    SettingsConfig,
    load_app_config,
)
from agent.context.token_counter import TokenCounter
from agent.context.context_manager import ContextManager
from agent.core.agent import Agent
from agent.core.model_retry import ModelRetryPolicy
from agent.domain.execution import TaskBudget
from agent.factory.model_factory import ModelFactory
from agent.security.audit import AuditSink
from agent.security.approval import (
    ApprovalManager,
    RejectAllApprovalManager,
)
from agent.security.manager import SecurityManager
from agent.security.output_guard import OutputGuard
from agent.security.policy import SecurityPolicy
from agent.security.resource_guard import ResourceGuard
from agent.skills.skill_loader import SkillLoader
from agent.skills.skill_manager import SkillManager
from agent.skills.skill_registry import SkillRegistry
from agent.skills.skill_selector import SkillSelector
from agent.sandbox.backends.docker import DockerBackend
from agent.sandbox.image_manager import ImageManager, ProjectImageBuilder
from agent.sandbox.image_resolver import ImageResolver
from agent.sandbox.manager import SandboxManager
from agent.sandbox.policy import SandboxPolicyCompiler
from agent.sandbox.runner import SandboxRunner
from agent.sandbox.transactions import TransactionManager
from agent.sandbox.types import ProjectBuildSettings, SandboxRuntimeSettings
from agent.sandbox.workspace import WorkspaceManager
from agent.storage.database import Database
from agent.storage.instance_lock import InstanceLock
from agent.storage.interfaces import (
    ExecutionRepository,
    MessageRepository,
    SkillInvocationRepository,
)
from agent.storage.recovery import ExecutionRecoveryService
from agent.storage.repositories import (
    SQLiteApprovalRepository,
    SQLiteAuditRepository,
    SQLiteConversationRepository,
    SQLiteExecutionRepository,
    SQLiteMessageRepository,
    SQLiteSkillInvocationRepository,
)
from agent.tools.builtin import (
    register_build_tools,
    register_command_tools,
    register_compose_tools,
    register_file_tools,
    register_search_tools,
    register_sandbox_diff_tools,
    register_skill_tools,
)
from agent.tools.executor import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.spec import ToolContext
from agent.utils.exceptions import ConfigurationError
from agent.utils.logger import configure_logging, get_logger


@dataclass(frozen=True, slots=True)
class ApplicationContainer:
    """应用完整生命周期的依赖集合。"""

    config: AppConfig
    model_factory: ModelFactory
    token_counter: TokenCounter
    context_manager: ContextManager
    skill_manager: SkillManager
    resource_guard: ResourceGuard
    security_manager: SecurityManager
    database: Database
    conversation_repository: SQLiteConversationRepository
    message_repository: MessageRepository
    execution_repository: ExecutionRepository
    audit_sink: AuditSink
    approval_repository: SQLiteApprovalRepository
    approval_manager: ApprovalManager
    skill_invocation_repository: SkillInvocationRepository
    tool_executor: ToolExecutor
    sandbox_runner: SandboxRunner | None
    instance_lock: InstanceLock

    def create_model(self, model_id: str | None = None) -> ModelAdapter:
        """按配置 ID 创建模型适配器；省略时使用默认模型。"""
        return self.model_factory.create(
            model_id or self.config.settings.default_model
        )

    def create_tool_context(
        self,
        *,
        conversation_id: str | None = None,
        task_id: str | None = None,
        task_budget: TaskBudget | None = None,
    ) -> ToolContext:
        """为一次 Agent 运行创建工具上下文，工作区根由 ResourceGuard 提供。"""
        return ToolContext(
            workspace_root=self.resource_guard.allowed_roots[0],
            resource_guard=self.resource_guard,
            conversation_id=conversation_id,
            task_id=task_id,
            task_budget=task_budget,
        )

    def create_agent(
        self,
        *,
        model_id: str | None = None,
        conversation_id: str | None = None,
        requested_skills: tuple[str, ...] = (),
        on_delta: DeltaCallback | None = None,
        task_budget: TaskBudget | None = None,
    ) -> Agent:
        """组装一次运行的 Agent，并绑定会话持久化、预算和重试策略。"""
        return Agent(
            adapter=self.create_model(model_id),
            tool_executor=self.tool_executor,
            tool_context=self.create_tool_context(
                conversation_id=conversation_id,
                task_budget=task_budget,
            ),
            token_counter=self.token_counter,
            context_manager=self.context_manager,
            skill_manager=self.skill_manager,
            requested_skills=requested_skills,
            on_delta=on_delta,
            max_iterations=self.config.settings.max_loop_iterations,
            model_retry=_model_retry_policy(self.config.settings),
            task_timeout_seconds=float(
                self.config.settings.task_timeout_seconds
            ),
            conversation_id=conversation_id,
            message_repository=(
                self.message_repository if conversation_id else None
            ),
        )

    def close(self) -> None:
        """释放托管代理和实例锁；应由运行时在任一前端退出时调用。"""
        if self.sandbox_runner is not None:
            self.sandbox_runner.stop_managed_proxy()
        self.instance_lock.release()


def build_application(
    *,
    config_dir: Path = DEFAULT_CONFIG_DIR,
    env: Mapping[str, str] | None = None,
    client_factory: Callable[..., object] | None = None,
    data_dir: Path | None = None,
    approval_manager: ApprovalManager | None = None,
    log_level_override: str | None = None,
) -> ApplicationContainer:
    """加载配置、初始化存储和工具，并执行启动恢复。

    构建顺序体现安全不变量：先完成配置校验，再初始化存储；只有在沙箱
    可用时才允许注册命令执行工具；执行恢复会修正上次崩溃留下的
    EXECUTING 记录；最后再返回可运行的 Agent 容器。
    """
    env_map = os.environ if env is None else env
    config = load_app_config(config_dir)
    effective_log_level = (
        log_level_override
        or env_map.get("AGENT_LOG_LEVEL")
        or config.settings.log_level
    )
    try:
        configure_logging(effective_log_level)
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc
    logger = get_logger("agent.bootstrap")
    logger.info(
        "application_starting",
        sandbox_enabled=config.sandbox.enabled,
        command_enabled=config.security.allow_command,
        log_level=effective_log_level.upper(),
    )
    logger.debug(
        "configuration_loaded",
        default_model=config.settings.default_model,
        model_count=len(config.models),
        allowed_root_count=len(config.security.allowed_roots),
        max_loop_iterations=config.settings.max_loop_iterations,
        task_timeout_seconds=config.settings.task_timeout_seconds,
        sandbox_enabled=config.sandbox.enabled,
        sandbox_backend=config.sandbox.backend,
        command_enabled=config.security.allow_command,
        workspace_write_enabled=config.security.allow_workspace_write,
        network_enabled=config.sandbox.network_enabled,
        managed_proxy_enabled=config.sandbox.managed_proxy_enabled,
    )
    factory = ModelFactory(
        config.models,
        env=env_map,
        client_factory=client_factory,
    )
    token_counter = TokenCounter(config.models)
    context_manager = ContextManager(token_counter)
    project_root = Path(config_dir).resolve().parent
    # data_dir 必须解析成绝对路径，锁文件和 SQLite 路径都依赖同一目录。
    if data_dir is None:
        configured = env_map.get("AGENT_DATA_DIR", config.settings.data_dir)
        data_dir = Path(configured).expanduser()
        if not data_dir.is_absolute():
            data_dir = project_root / data_dir
    data_dir = Path(data_dir).resolve()
    instance_lock = InstanceLock(data_dir / "agent.lock")
    # 用数据目录摘要生成稳定的本机实例 ID，写入执行租约和日志用于恢复。
    instance_id = hashlib.sha256(
        str(data_dir).encode("utf-8")
    ).hexdigest()[:16]
    database = Database(data_dir / "agent.db")
    database.initialize()
    logger.debug(
        "database_ready",
        schema_version=database.schema_version(),
    )
    conversation_repository = SQLiteConversationRepository(database)
    message_repository = SQLiteMessageRepository(database)
    audit_sink = SQLiteAuditRepository(database)
    execution_repository = SQLiteExecutionRepository(database)
    approval_repository = SQLiteApprovalRepository(database)
    skill_invocation_repository = SQLiteSkillInvocationRepository(database)
    skill_manager = SkillManager(
        loader=SkillLoader(
            builtin_root=config.skills.builtin_dir,
            user_root=data_dir / "skills",
            snapshot_root=data_dir / "skill_snapshots",
            trust_user_scripts=config.skills.trust_user_scripts,
        ),
        registry=SkillRegistry(),
        selector=SkillSelector(max_selected=config.skills.max_selected),
        auto_select=config.skills.auto_select,
    )
    skill_manager.refresh()
    logger.debug(
        "skills_ready",
        skill_count=len(skill_manager.registry.all()),
    )
    security_settings = config.security
    # 配置层与运行时层双重校验：没有沙箱时绝不注册宿主机命令回退。
    if security_settings.allow_command and not config.sandbox.enabled:
        raise ConfigurationError(
            "security 允许命令执行时必须显式启用 sandbox"
        )
    if config.sandbox.build.enabled and not config.sandbox.enabled:
        raise ConfigurationError(
            "sandbox.build 启用时必须同时启用 sandbox"
        )
    declared_roots = tuple(Path(root) for root in security_settings.allowed_roots)
    resource_guard = ResourceGuard(declared_roots)
    policy = SecurityPolicy(
        allowed_roots=resource_guard.allowed_roots,
        allow_read=security_settings.allow_read,
        allow_write=security_settings.allow_write,
        allow_delete=security_settings.allow_delete,
        require_delete_approval=security_settings.require_delete_approval,
        allow_command=security_settings.allow_command,
        allow_workspace_write=security_settings.allow_workspace_write,
        allow_network=security_settings.allow_network,
        require_command_approval=security_settings.require_command_approval,
        approval_expire_after_seconds=(
            security_settings.approval_expire_after_seconds
        ),
        command_max_resources=security_settings.command_max_resources,
        default_effect=security_settings.default_effect,
    )
    policy_version = _policy_version(config_dir)
    security_manager = SecurityManager(
        policy,
        resource_guard,
        policy_version=policy_version,
    )
    registry = ToolRegistry()
    register_file_tools(
        registry,
        enable_write=security_settings.allow_write,
        enable_delete=security_settings.allow_delete,
    )
    register_search_tools(registry)
    sandbox_runner: SandboxRunner | None = None
    project_builder: ProjectImageBuilder | None = None
    if config.sandbox.enabled:
        # 沙箱开启时构造运行组件；对象就绪后会在注册工具前恢复事务并清理孤儿资源。
        sandbox_settings = SandboxRuntimeSettings(
            backend=config.sandbox.backend,
            image=config.sandbox.image,
            default_workspace_mode=config.sandbox.default_workspace_mode,
            read_only_rootfs=config.sandbox.read_only_rootfs,
            no_new_privileges=config.sandbox.no_new_privileges,
            cap_drop_all=config.sandbox.cap_drop_all,
            resources=config.sandbox.resources,
            max_workspace_bytes=config.sandbox.max_workspace_bytes,
            max_session_seconds=config.sandbox.max_session_seconds,
            idle_timeout_seconds=config.sandbox.idle_timeout_seconds,
            max_active_sessions=config.sandbox.max_active_sessions,
            image_profiles=config.sandbox.image_profiles,
            allow_pull=config.sandbox.allow_pull,
            allowed_registries=config.sandbox.allowed_registries,
            instance_id=instance_id,
            network_enabled=config.sandbox.network_enabled,
            network_name=config.sandbox.network_name,
            proxy_url=config.sandbox.proxy_url,
            managed_proxy_enabled=(
                config.sandbox.managed_proxy_enabled
            ),
            managed_proxy_implementation=(
                config.sandbox.managed_proxy_implementation
            ),
            managed_proxy_image=(
                config.sandbox.managed_proxy_image
            ),
            managed_proxy_external_network=(
                config.sandbox.managed_proxy_external_network
            ),
            managed_proxy_container_name=(
                config.sandbox.managed_proxy_container_name
            ),
            managed_proxy_command=(
                config.sandbox.managed_proxy_command
            ),
            managed_proxy_allowed_domains=(
                config.sandbox.managed_proxy_allowed_domains
            ),
            managed_proxy_listen_port=(
                config.sandbox.managed_proxy_listen_port
            ),
        )
        backend = DockerBackend()
        workspace_manager = WorkspaceManager(data_dir / "sandboxes")
        image_resolver = ImageResolver()
        image_manager = ImageManager(
            allow_pull=config.sandbox.allow_pull,
            allowed_registries=config.sandbox.allowed_registries,
        )
        sandbox_runner = SandboxRunner(
            settings=sandbox_settings,
            policy_compiler=SandboxPolicyCompiler(),
            image_resolver=image_resolver,
            image_manager=image_manager,
            workspace_manager=workspace_manager,
            sandbox_manager=SandboxManager(
                backend,
                max_session_seconds=config.sandbox.max_session_seconds,
                idle_timeout_seconds=config.sandbox.idle_timeout_seconds,
                max_active_sessions=config.sandbox.max_active_sessions,
            ),
            transaction_manager=TransactionManager(
                data_dir / "transactions"
            ),
        )
        if config.sandbox.build.enabled:
            project_builder = ProjectImageBuilder(
                backend=backend,
                workspace_manager=workspace_manager,
                image_resolver=image_resolver,
                settings=ProjectBuildSettings(
                    dockerfile=config.sandbox.build.dockerfile,
                    builder=config.sandbox.build.builder,
                    timeout_seconds=config.sandbox.build.timeout_seconds,
                    output_bytes=config.sandbox.build.output_bytes,
                    max_context_bytes=config.sandbox.build.max_context_bytes,
                ),
            )
        sandbox_runner.recover_transactions(resource_guard)
        if config.sandbox.cleanup_orphans_on_startup:
            sandbox_runner.cleanup_orphans()
        sandbox_runner.ensure_managed_proxy()
        logger.debug(
            "sandbox_runtime_ready",
            backend=sandbox_settings.backend,
            image_configured=bool(sandbox_settings.image),
            image_profile_count=len(sandbox_settings.image_profiles),
            network_enabled=sandbox_settings.network_enabled,
            managed_proxy_enabled=sandbox_settings.managed_proxy_enabled,
            max_active_sessions=sandbox_settings.max_active_sessions,
            idle_timeout_seconds=sandbox_settings.idle_timeout_seconds,
        )
    recovery_report = ExecutionRecoveryService(
        execution_repository=execution_repository,
        message_repository=message_repository,
        audit_sink=audit_sink,
        policy_version=policy_version,
    ).recover()
    # 启动恢复只把无法确认的执行标为 UNKNOWN，不会自动重试有副作用的动作。
    if (
        recovery_report.executions_marked_unknown
        or recovery_report.tool_results_synthesized
    ):
        logger.warning(
            "startup_recovery_completed",
            executions_marked_unknown=len(
                recovery_report.executions_marked_unknown
            ),
            tool_results_synthesized=len(
                recovery_report.tool_results_synthesized
            ),
        )
    logger.debug(
        "startup_recovery_checked",
        executions_marked_unknown=len(
            recovery_report.executions_marked_unknown
        ),
        tool_results_synthesized=len(
            recovery_report.tool_results_synthesized
        ),
    )
    if sandbox_runner is not None and security_settings.allow_command:
        register_compose_tools(
            registry,
            runner=sandbox_runner,
            enable_start=True,
        )
    else:
        register_compose_tools(registry)
    if security_settings.allow_command:
        # 默认命令工具使用隔离副本；只有显式配置才额外注册可写/联网变体。
        if sandbox_runner is None:
            raise ConfigurationError("命令执行策略缺少 Sandbox Runner")
        register_command_tools(registry)
        register_sandbox_diff_tools(
            registry,
            runner=sandbox_runner,
            enable_apply=security_settings.allow_write,
        )
        if security_settings.allow_workspace_write:
            register_command_tools(
                registry,
                workspace_write=True,
                tool_name="run_command_workspace_write",
            )
        network_enabled = (
            config.sandbox.network_enabled
            and security_settings.allow_network
        )
        if network_enabled:
            register_command_tools(
                registry,
                network=True,
                tool_name="run_command_networked",
            )
            if security_settings.allow_workspace_write:
                register_command_tools(
                    registry,
                    workspace_write=True,
                    network=True,
                    tool_name="run_command_networked_workspace_write",
                )
        register_skill_tools(registry)
        if project_builder is not None:
            register_build_tools(
                registry,
                builder=project_builder,
                default_dockerfile=config.sandbox.build.dockerfile,
            )
    resolved_approval_manager = (
        approval_manager or RejectAllApprovalManager()
    )
    # 未注入交互审批器时默认拒绝所有待审批动作，保证 fail closed。
    logger.debug(
        "tools_registered",
        count=len(registry.definitions()),
        tools=[definition.name for definition in registry.definitions()],
    )
    tool_executor = ToolExecutor(
        registry=registry,
        security_manager=security_manager,
        audit_sink=audit_sink,
        execution_repository=execution_repository,
        output_guard=OutputGuard(),
        sandbox_runner=sandbox_runner,
        approval_repository=approval_repository,
        approval_manager=resolved_approval_manager,
        skill_invocation_repository=skill_invocation_repository,
        instance_id=instance_id,
        execution_lease_seconds=config.settings.execution_lease_seconds,
    )
    logger.info(
        "application_ready",
        sandbox_enabled=sandbox_runner is not None,
        instance_id=instance_id,
    )
    return ApplicationContainer(
        config=config,
        model_factory=factory,
        token_counter=token_counter,
        context_manager=context_manager,
        skill_manager=skill_manager,
        resource_guard=resource_guard,
        security_manager=security_manager,
        database=database,
        conversation_repository=conversation_repository,
        message_repository=message_repository,
        execution_repository=execution_repository,
        audit_sink=audit_sink,
        approval_repository=approval_repository,
        approval_manager=resolved_approval_manager,
        skill_invocation_repository=skill_invocation_repository,
        tool_executor=tool_executor,
        sandbox_runner=sandbox_runner,
        instance_lock=instance_lock,
    )


def _policy_version(config_dir: Path) -> str:
    """计算安全与沙箱配置的内容哈希，用于绑定审批和审计策略版本。"""
    digest = hashlib.sha256()
    for name in ("security.yaml", "sandbox.yaml"):
        path = Path(config_dir) / name
        if path.is_file():
            digest.update(name.encode("utf-8"))
            digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def _model_retry_policy(settings: SettingsConfig) -> ModelRetryPolicy:
    """把配置值转换为模型调用重试策略。"""
    retry = settings.model_retry
    return ModelRetryPolicy(
        max_attempts=retry.max_attempts,
        base_delay_seconds=retry.base_delay_seconds,
        max_delay_seconds=retry.max_delay_seconds,
        retry_transport=retry.retry_transport,
    )
