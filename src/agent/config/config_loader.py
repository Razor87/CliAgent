"""YAML 配置读取、类型校验和领域对象构造。

配置加载属于启动阶段的安全边界：任何字段类型错误、未授权能力组合或
未固定 digest 的镜像都会立即抛出 ConfigurationError，而不是采用宽松
默认值继续运行。默认原则是关闭高风险能力，只有显式配置才能开启。
"""

from __future__ import annotations

import math
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

import yaml

from agent.domain.common import Capability
from agent.domain.execution import ResourceLimits, WorkspaceMode
from agent.domain.model_config import (
    ModelConfig,
    ModelProtocol,
    ProviderProfile,
    ReasoningHistoryMode,
    ReasoningHistoryPolicy,
    ReasoningRequestStyle,
    TokenizerConfig,
)
from agent.domain.response import FinishReason, ModelCallErrorCategory
from agent.utils.exceptions import ConfigurationError

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG_DIR = PROJECT_ROOT / "config"


@dataclass(frozen=True, slots=True)
class ModelRetrySettings:
    """模型调用重试参数。"""

    max_attempts: int = 2
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 5.0
    retry_transport: bool = False


@dataclass(frozen=True, slots=True)
class SettingsConfig:
    """应用级运行参数，包括默认模型、预算、租约和重试。"""

    default_model: str
    max_loop_iterations: int = 8
    log_level: str = "INFO"
    data_dir: str = "data"
    task_timeout_seconds: int = 1800
    execution_lease_seconds: int = 900
    model_retry: ModelRetrySettings = field(
        default_factory=ModelRetrySettings
    )


@dataclass(frozen=True, slots=True)
class SecuritySettings:
    """安全策略配置；所有危险能力默认关闭。"""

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
    command_max_resources: ResourceLimits = ResourceLimits()
    default_effect: str = "deny"


@dataclass(frozen=True, slots=True)
class SandboxSettings:
    """Docker 沙箱的运行规格、镜像策略、资源和生命周期配置。"""

    enabled: bool = False
    backend: str = "docker"
    image: str | None = None
    image_profiles: Mapping[str, str] = field(default_factory=dict)
    allow_pull: bool = False
    allowed_registries: frozenset[str] = frozenset({"docker.io"})
    default_workspace_mode: WorkspaceMode = WorkspaceMode.ISOLATED_COPY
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
    read_only_rootfs: bool = True
    no_new_privileges: bool = True
    cap_drop_all: bool = True
    resources: ResourceLimits = ResourceLimits(
        cpus=2.0,
        memory_mb=2048,
        pids_limit=128,
        timeout_seconds=300,
        output_bytes=65536,
    )
    max_workspace_bytes: int = 100 * 1024 * 1024
    max_session_seconds: int = 3600
    idle_timeout_seconds: int = 1800
    max_active_sessions: int = 4
    cleanup_orphans_on_startup: bool = True
    build: "SandboxBuildSettings" = field(
        default_factory=lambda: SandboxBuildSettings()
    )


@dataclass(frozen=True, slots=True)
class SandboxBuildSettings:
    """项目镜像构建参数。"""

    enabled: bool = False
    dockerfile: str = "Dockerfile"
    builder: str = "default"
    timeout_seconds: int = 600
    output_bytes: int = 65536
    max_context_bytes: int = 100 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class SkillsSettings:
    """Skill 目录、选择数量和用户脚本信任策略。"""

    builtin_dir: Path
    auto_select: bool = True
    max_selected: int = 2
    trust_user_scripts: bool = False


@dataclass(frozen=True, slots=True)
class AppConfig:
    """一次启动所需的全部配置集合。"""

    models: Mapping[str, ModelConfig]
    settings: SettingsConfig
    security: SecuritySettings
    sandbox: SandboxSettings
    skills: SkillsSettings


def _read_mapping(path: Path) -> dict[str, Any]:
    """读取 YAML 文件并保证顶层是映射；错误统一包装为配置异常。"""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigurationError(f"配置文件不存在: {path}") from exc
    except OSError as exc:
        raise ConfigurationError(f"无法读取配置文件 {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigurationError(f"YAML 解析失败 {path}: {exc}") from exc

    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigurationError(f"配置文件顶层必须是对象: {path}")
    return raw


def _required_str(raw: Mapping[str, Any], key: str, *, where: str) -> str:
    """读取必填非空字符串字段。"""
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{where}.{key} 必须是非空字符串")
    return value.strip()


def _optional_str(
    raw: Mapping[str, Any], key: str, *, where: str
) -> str | None:
    """读取可省略字符串；出现时必须是空白剥离后的非空值。"""
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{where}.{key} 必须是非空字符串或省略")
    return value.strip()


def _positive_int(raw: Mapping[str, Any], key: str, *, where: str) -> int:
    """读取正整数，并排除会被 Python 当作 int 的 bool。"""
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigurationError(f"{where}.{key} 必须是正整数")
    return value


def _capability_set(value: Any, *, where: str) -> frozenset[Capability]:
    """把能力名称列表解析为 Capability 集合，拒绝未知能力。"""
    if value is None:
        return frozenset()
    if not isinstance(value, list):
        raise ConfigurationError(f"{where} 必须是能力名称列表")
    try:
        return frozenset(Capability(item) for item in value)
    except ValueError as exc:
        raise ConfigurationError(f"{where} 包含未知能力: {exc}") from exc


def _parse_reasoning_policy(raw: Any, *, where: str) -> ReasoningHistoryPolicy:
    """解析历史推理内容的留存模式。"""
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{where} 必须是对象")
    try:
        mode = ReasoningHistoryMode(raw.get("mode"))
    except ValueError as exc:
        raise ConfigurationError(f"{where}.mode 非法: {exc}") from exc
    preserve = raw.get("preserve_unchanged", True)
    if not isinstance(preserve, bool):
        raise ConfigurationError(f"{where}.preserve_unchanged 必须是布尔值")
    return ReasoningHistoryPolicy(mode=mode, preserve_unchanged=preserve)


def _parse_finish_reason_map(
    raw: Any, *, where: str
) -> dict[str, FinishReason]:
    """解析供应商 raw finish_reason 到统一枚举的映射。"""
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{where} 必须是对象")
    result: dict[str, FinishReason] = {}
    for raw_value, normalized_value in raw.items():
        if not isinstance(raw_value, str) or not raw_value:
            raise ConfigurationError(f"{where} 的原始值必须是非空字符串")
        try:
            normalized = FinishReason(normalized_value)
        except ValueError as exc:
            raise ConfigurationError(
                f"{where}.{raw_value} 映射到未知 FinishReason: {normalized_value}"
            ) from exc
        if normalized is FinishReason.STOP and raw_value != "stop":
            raise ConfigurationError(
                f"{where}.{raw_value} 不能映射为非标准值 stop"
            )
        result[raw_value] = normalized
    return result


def _parse_error_code_map(
    raw: Any, *, where: str
) -> dict[str, ModelCallErrorCategory]:
    """解析供应商原始错误码到统一错误分类的映射。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{where} 必须是对象")
    result: dict[str, ModelCallErrorCategory] = {}
    for code, category in raw.items():
        if not isinstance(code, str) or not code:
            raise ConfigurationError(f"{where} 的错误码必须是非空字符串")
        try:
            result[code] = ModelCallErrorCategory(category)
        except ValueError as exc:
            raise ConfigurationError(
                f"{where}.{code} 映射到未知错误分类: {category}"
            ) from exc
    return result


def _parse_provider_profile(raw: Any, *, where: str) -> ProviderProfile:
    """解析供应商协议 Profile，并检查映射值均属于领域枚举。"""
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{where} 必须是对象")
    version = _required_str(raw, "version", where=where)
    api_surface = _required_str(raw, "api_surface", where=where)
    finish_map = _parse_finish_reason_map(
        raw.get("finish_reason_map"), where=f"{where}.finish_reason_map"
    )
    if not finish_map:
        raise ConfigurationError(f"{where}.finish_reason_map 不能为空")
    reasoning = _parse_reasoning_policy(
        raw.get("reasoning_history"), where=f"{where}.reasoning_history"
    )
    try:
        reasoning_style = ReasoningRequestStyle(
            raw.get("reasoning_request_style", "none")
        )
    except ValueError as exc:
        raise ConfigurationError(
            f"{where}.reasoning_request_style 非法: {exc}"
        ) from exc
    errors = _parse_error_code_map(
        raw.get("error_code_map"), where=f"{where}.error_code_map"
    )
    return ProviderProfile(
        version=version,
        api_surface=api_surface,
        finish_reason_map=finish_map,
        reasoning_history=reasoning,
        reasoning_request_style=reasoning_style,
        error_code_map=errors,
    )


def _parse_tokenizer(raw: Any, *, where: str) -> TokenizerConfig | None:
    """解析可选的本地 Tokenizer 配置及安全余量。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{where} 必须是对象")
    tokenizer_id = _required_str(raw, "id", where=where)
    ratio = raw.get("safety_margin_ratio", 0.10)
    if (
        isinstance(ratio, bool)
        or not isinstance(ratio, (int, float))
        or not 0 <= float(ratio) <= 1
    ):
        raise ConfigurationError(f"{where}.safety_margin_ratio 必须在 0 到 1 之间")
    minimum = raw.get("minimum_margin_tokens", 256)
    if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 0:
        raise ConfigurationError(f"{where}.minimum_margin_tokens 必须是非负整数")
    return TokenizerConfig(
        id=tokenizer_id,
        safety_margin_ratio=float(ratio),
        minimum_margin_tokens=minimum,
    )


def parse_model_config(config_id: str, raw: Any) -> ModelConfig:
    """把一个 models.yaml 条目解析为不可变 ModelConfig。"""
    where = f"models.{config_id}"
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{where} 必须是对象")

    try:
        protocol = ModelProtocol(raw.get("protocol"))
    except ValueError as exc:
        raise ConfigurationError(f"{where}.protocol 非法: {exc}") from exc

    model = _required_str(raw, "model", where=where)
    api_key_env = _required_str(raw, "api_key_env", where=where)
    provider = _required_str(raw, "provider", where=where)
    base_url = _optional_str(raw, "base_url", where=where)
    base_url_env = _optional_str(raw, "base_url_env", where=where)
    model_env = _optional_str(raw, "model_env", where=where)

    context_window = _positive_int(raw, "context_window", where=where)
    max_output_tokens = _positive_int(raw, "max_output_tokens", where=where)
    if max_output_tokens > context_window:
        raise ConfigurationError(
            f"{where}.max_output_tokens 不能大于 context_window"
        )

    timeout = raw.get("request_timeout_seconds", 120.0)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        raise ConfigurationError(f"{where}.request_timeout_seconds 必须是正数")

    configured = _capability_set(
        raw.get("configured_capabilities"),
        where=f"{where}.configured_capabilities",
    )
    verified_raw = raw.get("verified_capabilities")
    verified = (
        None
        if verified_raw is None
        else _capability_set(verified_raw, where=f"{where}.verified_capabilities")
    )
    if verified is not None and not verified.issubset(configured):
        raise ConfigurationError(
            f"{where}.verified_capabilities 不能包含未配置声明的能力"
        )

    return ModelConfig(
        config_id=config_id,
        provider=provider,
        protocol=protocol,
        model=model,
        api_key_env=api_key_env,
        base_url=base_url,
        base_url_env=base_url_env,
        model_env=model_env,
        configured_capabilities=configured,
        verified_capabilities=verified,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        request_timeout_seconds=float(timeout),
        tokenizer=_parse_tokenizer(raw.get("tokenizer"), where=f"{where}.tokenizer"),
        provider_profile=_parse_provider_profile(
            raw.get("provider_profile"), where=f"{where}.provider_profile"
        ),
    )


def load_models(path: Path) -> dict[str, ModelConfig]:
    """加载全部模型配置并以 config_id 为键返回。"""
    raw = _read_mapping(path)
    models_raw = raw.get("models")
    if not isinstance(models_raw, dict) or not models_raw:
        raise ConfigurationError(f"{path} 中 models 必须是非空对象")
    return {
        config_id: parse_model_config(config_id, config_raw)
        for config_id, config_raw in models_raw.items()
    }


def load_settings(path: Path) -> SettingsConfig:
    """加载并校验 settings.yaml；限制超时和重试次数，防止失控配置。"""
    raw = _read_mapping(path)
    default_model = _required_str(raw, "default_model", where="settings")
    max_iterations = raw.get("max_loop_iterations", 8)
    if (
        isinstance(max_iterations, bool)
        or not isinstance(max_iterations, int)
        or max_iterations <= 0
    ):
        raise ConfigurationError("settings.max_loop_iterations 必须是正整数")
    log_level = raw.get("log_level", "INFO")
    if (
        not isinstance(log_level, str)
        or log_level.upper() not in logging.getLevelNamesMapping()
    ):
        raise ConfigurationError(
            "settings.log_level 必须是有效日志级别"
        )
    data_dir = raw.get("data_dir", "data")
    if not isinstance(data_dir, str) or not data_dir.strip():
        raise ConfigurationError("settings.data_dir 必须是非空字符串")
    task_timeout_seconds = raw.get("task_timeout_seconds", 1800)
    if (
        isinstance(task_timeout_seconds, bool)
        or not isinstance(task_timeout_seconds, int)
        or not 1 <= task_timeout_seconds <= 86_400
    ):
        raise ConfigurationError(
            "settings.task_timeout_seconds 必须是 1 到 86400 的整数"
        )
    execution_lease_seconds = raw.get("execution_lease_seconds", 900)
    if (
        isinstance(execution_lease_seconds, bool)
        or not isinstance(execution_lease_seconds, int)
        or not 1 <= execution_lease_seconds <= 86_400
    ):
        raise ConfigurationError(
            "settings.execution_lease_seconds 必须是 1 到 86400 的整数"
        )
    retry_raw = raw.get("model_retry", {})
    if not isinstance(retry_raw, dict):
        raise ConfigurationError("settings.model_retry 必须是对象")
    max_attempts = retry_raw.get("max_attempts", 2)
    if (
        isinstance(max_attempts, bool)
        or not isinstance(max_attempts, int)
        or not 1 <= max_attempts <= 10
    ):
        raise ConfigurationError(
            "settings.model_retry.max_attempts 必须是 1 到 10 的整数"
        )
    base_delay = retry_raw.get("base_delay_seconds", 0.5)
    max_delay = retry_raw.get("max_delay_seconds", 5.0)
    for key, value in (
        ("base_delay_seconds", base_delay),
        ("max_delay_seconds", max_delay),
    ):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) < 0
        ):
            raise ConfigurationError(
                f"settings.model_retry.{key} 必须是非负有限数"
            )
    retry_transport = retry_raw.get("retry_transport", False)
    if not isinstance(retry_transport, bool):
        raise ConfigurationError(
            "settings.model_retry.retry_transport 必须是布尔值"
        )
    return SettingsConfig(
        default_model=default_model,
        max_loop_iterations=max_iterations,
        log_level=log_level.upper(),
        data_dir=data_dir.strip(),
        task_timeout_seconds=task_timeout_seconds,
        execution_lease_seconds=execution_lease_seconds,
        model_retry=ModelRetrySettings(
            max_attempts=max_attempts,
            base_delay_seconds=float(base_delay),
            max_delay_seconds=float(max_delay),
            retry_transport=retry_transport,
        ),
    )


def load_security(
    path: Path,
    *,
    project_root: Path,
) -> SecuritySettings:
    """加载 security.yaml，强制 default deny 和命令执行必须使用沙箱。"""
    raw = _read_mapping(path)
    security_raw = raw.get("security")
    if not isinstance(security_raw, dict):
        raise ConfigurationError(f"{path} 缺少 security 对象")
    default_effect = security_raw.get("default_effect", "deny")
    if default_effect != "deny":
        raise ConfigurationError("security.default_effect 当前必须为 deny")
    workspace = security_raw.get("workspace")
    if not isinstance(workspace, dict):
        raise ConfigurationError("security.workspace 必须是对象")
    roots_raw = workspace.get("allowed_roots")
    if not isinstance(roots_raw, list) or not roots_raw:
        raise ConfigurationError("security.workspace.allowed_roots 必须是非空列表")
    roots: list[Path] = []
    for item in roots_raw:
        if not isinstance(item, str) or not item.strip():
            raise ConfigurationError("allowed_roots 元素必须是非空字符串")
        candidate = Path(item).expanduser()
        if not candidate.is_absolute():
            candidate = project_root / candidate
        candidate = candidate.resolve()
        if not candidate.is_dir():
            raise ConfigurationError(f"allowed_root 不是目录: {item}")
        roots.append(candidate)

    def bool_value(key: str, default: bool) -> bool:
        """读取 workspace 下的严格布尔开关。"""
        value = workspace.get(key, default)
        if not isinstance(value, bool):
            raise ConfigurationError(f"security.workspace.{key} 必须是布尔值")
        return value

    command_raw = security_raw.get("command_execution", {})
    if not isinstance(command_raw, dict):
        raise ConfigurationError("security.command_execution 必须是对象")
    allow_command = command_raw.get("enabled", False)
    require_sandbox = command_raw.get("require_sandbox", True)
    require_approval = command_raw.get("require_approval", True)
    allow_workspace_write = command_raw.get("allow_workspace_write", False)
    allow_network = command_raw.get("allow_network", False)
    if (
        not isinstance(allow_command, bool)
        or not isinstance(require_sandbox, bool)
        or not isinstance(require_approval, bool)
        or not isinstance(allow_workspace_write, bool)
        or not isinstance(allow_network, bool)
    ):
        raise ConfigurationError(
            "security.command_execution 的 enabled/require_sandbox/require_approval 必须是布尔值"
        )
    if allow_command and not require_sandbox:
        raise ConfigurationError(
            "command_execution 启用时必须 require_sandbox=true"
        )
    if allow_workspace_write and not allow_command:
        raise ConfigurationError(
            "allow_workspace_write=true 时必须先启用 command_execution"
        )
    if allow_network and not allow_command:
        raise ConfigurationError(
            "allow_network=true 时必须先启用 command_execution"
        )
    command_limits = ResourceLimits(
        cpus=_optional_number(
            command_raw, "max_cpus", 2.0, where="security.command_execution"
        ),
        memory_mb=_optional_int(
            command_raw, "max_memory_mb", 2048, where="security.command_execution"
        ),
        pids_limit=_optional_int(
            command_raw, "max_pids", 128, where="security.command_execution"
        ),
        timeout_seconds=_optional_int(
            command_raw,
            "max_timeout_seconds",
            300,
            where="security.command_execution",
        ),
        output_bytes=_optional_int(
            command_raw,
            "max_output_bytes",
            65536,
            where="security.command_execution",
        ),
    )
    approval_raw = security_raw.get("approval", {})
    if not isinstance(approval_raw, dict):
        raise ConfigurationError("security.approval 必须是对象")
    approval_expire_after_seconds = approval_raw.get(
        "expire_after_seconds",
        300,
    )
    if (
        isinstance(approval_expire_after_seconds, bool)
        or not isinstance(approval_expire_after_seconds, int)
        or not 1 <= approval_expire_after_seconds <= 86_400
    ):
        raise ConfigurationError(
            "security.approval.expire_after_seconds 必须是 1 到 86400 的整数"
        )
    return SecuritySettings(
        allowed_roots=tuple(roots),
        allow_read=bool_value("allow_read", True),
        allow_write=bool_value("allow_write", False),
        allow_delete=bool_value("allow_delete", False),
        require_delete_approval=bool_value(
            "delete_requires_approval", True
        ),
        allow_command=allow_command,
        allow_workspace_write=allow_workspace_write,
        allow_network=allow_network,
        require_command_approval=require_approval,
        approval_expire_after_seconds=approval_expire_after_seconds,
        command_max_resources=command_limits,
        default_effect=default_effect,
    )


def load_sandbox(path: Path) -> SandboxSettings:
    """加载沙箱配置并验证镜像 digest、网络域名和资源边界。"""
    raw = _read_mapping(path)
    sandbox_raw = raw.get("sandbox")
    if not isinstance(sandbox_raw, dict):
        raise ConfigurationError(f"{path} 缺少 sandbox 对象")

    enabled = sandbox_raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigurationError("sandbox.enabled 必须是布尔值")
    backend = sandbox_raw.get("backend", "docker")
    if backend != "docker":
        raise ConfigurationError("当前阶段只支持 docker sandbox backend")
    image = sandbox_raw.get("image")
    if image is not None and (not isinstance(image, str) or not image.strip()):
        raise ConfigurationError("sandbox.image 必须是非空字符串或 null")
    if isinstance(image, str) and "@sha256:" not in image:
        raise ConfigurationError("sandbox.image 必须固定到 digest")
    profiles_raw = sandbox_raw.get("image_profiles", {})
    if not isinstance(profiles_raw, dict):
        raise ConfigurationError("sandbox.image_profiles 必须是对象")
    image_profiles: dict[str, str] = {}
    for project_type, profile_image in profiles_raw.items():
        if not isinstance(project_type, str) or not project_type:
            raise ConfigurationError("sandbox.image_profiles 的键必须是非空字符串")
        if profile_image is None:
            continue
        if (
            not isinstance(profile_image, str)
            or "@sha256:" not in profile_image
        ):
            raise ConfigurationError(
                f"sandbox.image_profiles.{project_type} 必须固定到 digest"
            )
        image_profiles[project_type] = profile_image

    allow_pull = sandbox_raw.get("allow_pull", False)
    if not isinstance(allow_pull, bool):
        raise ConfigurationError("sandbox.allow_pull 必须是布尔值")
    registries_raw = sandbox_raw.get("allowed_registries", ["docker.io"])
    if not isinstance(registries_raw, list) or not registries_raw:
        raise ConfigurationError("sandbox.allowed_registries 必须是非空列表")
    allowed_registries: set[str] = set()
    for registry in registries_raw:
        if not isinstance(registry, str) or not registry.strip():
            raise ConfigurationError("allowed_registries 元素必须是非空字符串")
        allowed_registries.add(registry.strip())

    workspace_raw = sandbox_raw.get("workspace", {})
    if not isinstance(workspace_raw, dict):
        raise ConfigurationError("sandbox.workspace 必须是对象")
    try:
        default_mode = WorkspaceMode(
            workspace_raw.get("default_mode", WorkspaceMode.ISOLATED_COPY.value)
        )
    except ValueError as exc:
        raise ConfigurationError(f"sandbox.workspace.default_mode 非法: {exc}") from exc
    if default_mode is WorkspaceMode.WORKSPACE_WRITE:
        raise ConfigurationError("当前阶段不允许 workspace_write 默认模式")

    network_raw = sandbox_raw.get("network", {})
    if not isinstance(network_raw, dict):
        raise ConfigurationError("sandbox.network 必须是对象")
    network_enabled = network_raw.get("enabled", False)
    if not isinstance(network_enabled, bool):
        raise ConfigurationError("sandbox.network.enabled 必须是布尔值")
    network_name = network_raw.get("docker_network")
    proxy_url = network_raw.get("proxy_url")
    parsed_proxy = None
    if network_enabled:
        if (
            not isinstance(network_name, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", network_name)
        ):
            raise ConfigurationError(
                "sandbox.network.docker_network 名称非法"
            )
        if not isinstance(proxy_url, str):
            raise ConfigurationError(
                "sandbox.network.proxy_url 必须是字符串"
            )
        parsed_proxy = urlsplit(proxy_url)
        if (
            parsed_proxy.scheme not in {"http", "https"}
            or not parsed_proxy.hostname
            or parsed_proxy.username is not None
            or parsed_proxy.password is not None
        ):
            raise ConfigurationError(
                "sandbox.network.proxy_url 必须是无内嵌凭据的 http/https URL"
            )
    managed_proxy_raw = network_raw.get("managed_proxy", {})
    if not isinstance(managed_proxy_raw, dict):
        raise ConfigurationError(
            "sandbox.network.managed_proxy 必须是对象"
        )
    managed_proxy_enabled = managed_proxy_raw.get("enabled", False)
    if not isinstance(managed_proxy_enabled, bool):
        raise ConfigurationError(
            "sandbox.network.managed_proxy.enabled 必须是布尔值"
        )
    managed_proxy_implementation = managed_proxy_raw.get(
        "implementation",
        "command",
    )
    if managed_proxy_implementation not in {"command", "builtin"}:
        raise ConfigurationError(
            "sandbox.network.managed_proxy.implementation "
            "必须是 command 或 builtin"
        )
    managed_proxy_image = managed_proxy_raw.get("image")
    if managed_proxy_image is not None and (
        not isinstance(managed_proxy_image, str)
        or "@sha256:" not in managed_proxy_image
    ):
        raise ConfigurationError(
            "sandbox.network.managed_proxy.image 必须是固定 digest"
        )
    managed_proxy_external_network = managed_proxy_raw.get(
        "external_network",
        "agent-egress-external",
    )
    if (
        not isinstance(managed_proxy_external_network, str)
        or not re.fullmatch(
            r"[A-Za-z0-9_.-]{1,128}",
            managed_proxy_external_network,
        )
    ):
        raise ConfigurationError(
            "sandbox.network.managed_proxy.external_network 名称非法"
        )
    managed_proxy_container_name = managed_proxy_raw.get(
        "container_name",
        "agent-proxy",
    )
    if (
        not isinstance(managed_proxy_container_name, str)
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}",
            managed_proxy_container_name,
        )
    ):
        raise ConfigurationError(
            "sandbox.network.managed_proxy.container_name 名称非法"
        )
    command_raw = managed_proxy_raw.get("command", [])
    if not isinstance(command_raw, list) or not all(
        isinstance(item, str)
        and item
        and len(item) <= 4096
        and "\x00" not in item
        for item in command_raw
    ):
        raise ConfigurationError(
            "sandbox.network.managed_proxy.command 必须是字符串数组"
        )
    allowed_domains_raw = managed_proxy_raw.get("allowed_domains", [])
    if not isinstance(allowed_domains_raw, list) or not all(
        isinstance(item, str) and _valid_network_domain(item)
        for item in allowed_domains_raw
    ):
        raise ConfigurationError(
            "sandbox.network.managed_proxy.allowed_domains 必须是合法域名列表"
        )
    managed_proxy_listen_port = managed_proxy_raw.get("listen_port", 8080)
    if (
        isinstance(managed_proxy_listen_port, bool)
        or not isinstance(managed_proxy_listen_port, int)
        or not 1 <= managed_proxy_listen_port <= 65535
    ):
        raise ConfigurationError(
            "sandbox.network.managed_proxy.listen_port 必须是合法端口"
        )
    if managed_proxy_enabled:
        if not enabled:
            raise ConfigurationError(
                "启用 managed_proxy 时必须启用 sandbox"
            )
        if not network_enabled:
            raise ConfigurationError(
                "启用 managed_proxy 时必须启用 sandbox.network"
            )
        if not isinstance(managed_proxy_image, str):
            raise ConfigurationError(
                "启用 managed_proxy 时必须配置固定 digest image"
            )
        if (
            managed_proxy_implementation == "command"
            and not command_raw
        ):
            raise ConfigurationError(
                "启用 managed_proxy 时必须配置可信 command"
            )
        if (
            managed_proxy_implementation == "builtin"
            and command_raw
        ):
            raise ConfigurationError(
                "builtin proxy 不允许自定义 command"
            )
        if not allowed_domains_raw:
            raise ConfigurationError(
                "启用 managed_proxy 时必须配置 allowed_domains"
            )
        if managed_proxy_external_network == network_name:
            raise ConfigurationError(
                "managed_proxy 的 internal/external network 不能相同"
            )
        if (
            parsed_proxy is None
            or parsed_proxy.hostname != managed_proxy_container_name
            or (parsed_proxy.port or (443 if parsed_proxy.scheme == "https" else 80))
            != managed_proxy_listen_port
        ):
            raise ConfigurationError(
                "managed_proxy 启用时 proxy_url 必须匹配容器名和监听端口"
            )
    if network_enabled and not enabled:
        raise ConfigurationError(
            "启用 sandbox.network 时必须启用 sandbox"
        )

    defaults = sandbox_raw.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ConfigurationError("sandbox.defaults 必须是对象")
    resources_raw = defaults.get("resources", {})
    if not isinstance(resources_raw, dict):
        raise ConfigurationError("sandbox.defaults.resources 必须是对象")
    resources = ResourceLimits(
        cpus=_optional_number(
            resources_raw, "cpus", 2.0, where="sandbox.defaults.resources"
        ),
        memory_mb=_optional_int(
            resources_raw,
            "memory_mb",
            2048,
            where="sandbox.defaults.resources",
        ),
        pids_limit=_optional_int(
            resources_raw,
            "pids_limit",
            128,
            where="sandbox.defaults.resources",
        ),
        timeout_seconds=_optional_int(
            resources_raw,
            "timeout_seconds",
            300,
            where="sandbox.defaults.resources",
        ),
        output_bytes=_optional_int(
            resources_raw,
            "output_bytes",
            65536,
            where="sandbox.defaults.resources",
        ),
    )
    max_workspace_bytes = _optional_int(
        sandbox_raw,
        "max_workspace_bytes",
        100 * 1024 * 1024,
        where="sandbox",
    )
    lifecycle_raw = sandbox_raw.get("lifecycle", {})
    if not isinstance(lifecycle_raw, dict):
        raise ConfigurationError("sandbox.lifecycle 必须是对象")
    max_session_seconds = _optional_int(
        lifecycle_raw,
        "max_session_seconds",
        3600,
        where="sandbox.lifecycle",
    )
    idle_timeout_seconds = _optional_int(
        lifecycle_raw,
        "idle_timeout_seconds",
        1800,
        where="sandbox.lifecycle",
    )
    max_active_sessions = _optional_int(
        lifecycle_raw,
        "max_active_sessions",
        4,
        where="sandbox.lifecycle",
    )
    cleanup_orphans_on_startup = _optional_bool(
        lifecycle_raw,
        "cleanup_orphans_on_startup",
        True,
        where="sandbox.lifecycle",
    )
    build_raw = sandbox_raw.get("build", {})
    if not isinstance(build_raw, dict):
        raise ConfigurationError("sandbox.build 必须是对象")
    build_enabled = _optional_bool(
        build_raw, "enabled", False, where="sandbox.build"
    )
    dockerfile = build_raw.get("dockerfile", "Dockerfile")
    if (
        not isinstance(dockerfile, str)
        or not dockerfile.strip()
        or Path(dockerfile).is_absolute()
        or ".." in Path(dockerfile).parts
    ):
        raise ConfigurationError("sandbox.build.dockerfile 必须是工作区相对路径")
    builder = build_raw.get("builder", "default")
    if not isinstance(builder, str) or not builder.strip():
        raise ConfigurationError("sandbox.build.builder 必须是非空字符串")
    build = SandboxBuildSettings(
        enabled=build_enabled,
        dockerfile=dockerfile.strip(),
        builder=builder.strip(),
        timeout_seconds=_optional_int(
            build_raw,
            "timeout_seconds",
            600,
            where="sandbox.build",
        ),
        output_bytes=_optional_int(
            build_raw,
            "output_bytes",
            65536,
            where="sandbox.build",
        ),
        max_context_bytes=_optional_int(
            build_raw,
            "max_context_bytes",
            100 * 1024 * 1024,
            where="sandbox.build",
        ),
    )
    if enabled and not image and not image_profiles and not build.enabled:
        raise ConfigurationError(
            "启用 sandbox 时必须配置 image、image_profiles 或受控 build"
        )
    return SandboxSettings(
        enabled=enabled,
        backend=backend,
        image=image.strip() if isinstance(image, str) else None,
        image_profiles=image_profiles,
        allow_pull=allow_pull,
        allowed_registries=frozenset(allowed_registries),
        default_workspace_mode=default_mode,
        network_enabled=network_enabled,
        network_name=network_name if isinstance(network_name, str) else None,
        proxy_url=proxy_url if isinstance(proxy_url, str) else None,
        managed_proxy_enabled=managed_proxy_enabled,
        managed_proxy_implementation=managed_proxy_implementation,
        managed_proxy_image=managed_proxy_image,
        managed_proxy_external_network=managed_proxy_external_network,
        managed_proxy_container_name=managed_proxy_container_name,
        managed_proxy_command=tuple(command_raw),
        managed_proxy_allowed_domains=tuple(
            domain.casefold()
            for domain in allowed_domains_raw
        ),
        managed_proxy_listen_port=managed_proxy_listen_port,
        read_only_rootfs=_optional_bool(
            defaults,
            "read_only_rootfs",
            True,
            where="sandbox.defaults",
        ),
        no_new_privileges=_optional_bool(
            defaults,
            "no_new_privileges",
            True,
            where="sandbox.defaults",
        ),
        cap_drop_all=_optional_bool(
            defaults,
            "cap_drop_all",
            True,
            where="sandbox.defaults",
        ),
        resources=resources,
        max_workspace_bytes=max_workspace_bytes,
        max_session_seconds=max_session_seconds,
        idle_timeout_seconds=idle_timeout_seconds,
        max_active_sessions=max_active_sessions,
        cleanup_orphans_on_startup=cleanup_orphans_on_startup,
        build=build,
    )


def _valid_network_domain(value: str) -> bool:
    """检查受控代理域名格式；只接受规范化 ASCII 域名。"""
    domain = value.strip().casefold()
    return (
        bool(domain)
        and len(domain) <= 253
        and ".." not in domain
        and all(part for part in domain.split("."))
        and re.fullmatch(r"[a-z0-9.-]+", domain) is not None
    )


def load_skills(
    path: Path,
    *,
    project_root: Path,
) -> SkillsSettings:
    """加载 Skill 配置；用户脚本默认不受信任。"""
    raw = _read_mapping(path)
    skills_raw = raw.get("skills")
    if not isinstance(skills_raw, dict):
        raise ConfigurationError(f"{path} 缺少 skills 对象")
    builtin_raw = skills_raw.get("builtin_dir", "skills")
    if not isinstance(builtin_raw, str) or not builtin_raw.strip():
        raise ConfigurationError("skills.builtin_dir 必须是非空字符串")
    builtin_dir = Path(builtin_raw).expanduser()
    if not builtin_dir.is_absolute():
        builtin_dir = project_root / builtin_dir
    builtin_dir = builtin_dir.resolve()
    auto_select = _optional_bool(
        skills_raw,
        "auto_select",
        True,
        where="skills",
    )
    max_selected = _optional_int(
        skills_raw,
        "max_selected",
        2,
        where="skills",
    )
    trust_user_scripts = _optional_bool(
        skills_raw,
        "trust_user_scripts",
        False,
        where="skills",
    )
    return SkillsSettings(
        builtin_dir=builtin_dir,
        auto_select=auto_select,
        max_selected=max_selected,
        trust_user_scripts=trust_user_scripts,
    )


def load_app_config(
    config_dir: Path = DEFAULT_CONFIG_DIR,
) -> AppConfig:
    """加载整套配置，并确认 default_model 在模型表中存在。"""
    config_dir = Path(config_dir).resolve()
    models = load_models(config_dir / "models.yaml")
    settings = load_settings(config_dir / "settings.yaml")
    security = load_security(
        config_dir / "security.yaml",
        project_root=config_dir.parent,
    )
    sandbox = load_sandbox(config_dir / "sandbox.yaml")
    skills = load_skills(
        config_dir / "skills.yaml",
        project_root=config_dir.parent,
    )
    if settings.default_model not in models:
        raise ConfigurationError(
            f"settings.default_model={settings.default_model!r} 不存在于 models.yaml"
        )
    return AppConfig(
        models=models,
        settings=settings,
        security=security,
        sandbox=sandbox,
        skills=skills,
    )


def _optional_int(
    raw: Mapping[str, Any],
    key: str,
    default: int,
    *,
    where: str,
) -> int:
    """读取可选正整数，省略时使用默认值。"""
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigurationError(f"{where}.{key} 必须是正整数")
    return value


def _optional_number(
    raw: Mapping[str, Any],
    key: str,
    default: float,
    *,
    where: str,
) -> float:
    """读取可选正数，并将其统一转换为 float。"""
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ConfigurationError(f"{where}.{key} 必须是正数")
    return float(value)


def _optional_bool(
    raw: Mapping[str, Any],
    key: str,
    default: bool,
    *,
    where: str,
) -> bool:
    """读取严格布尔值，避免字符串值被误解释。"""
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ConfigurationError(f"{where}.{key} 必须是布尔值")
    return value
