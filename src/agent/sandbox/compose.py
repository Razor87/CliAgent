"""Docker Compose 文件的受限静态解析与运行规格生成。

这里不直接执行 `docker compose up`。Compose 文件先被解析为服务计划和
问题列表，凡是包含 build、privileged、宿主挂载、端口、设备、凭据文件、
危险 namespace 等服务都会被标记为不兼容；只有通过检查的固定 digest
服务才能转换成受控容器规格。
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any, Mapping

import yaml

from .types import ComposeDependency, ComposeHealthcheck
from agent.utils.exceptions import SandboxError
from agent.utils.logger import get_logger


_SERVICE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)")
_UNSAFE_SECURITY_OPTIONS = (
    "apparmor=unconfined",
    "label=disable",
    "seccomp=unconfined",
)


@dataclass(frozen=True, slots=True)
class ComposeIssue:
    """Compose 服务或依赖图的一个策略/格式问题。"""

    code: str
    message: str
    service: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        """转换为可序列化的结构化结果。"""
        return {
            "service": self.service,
            "code": self.code,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class ComposeServicePlan:
    """单个 Compose 服务的静态检查摘要。"""

    name: str
    image: str | None
    depends_on: tuple[str, ...]
    environment_keys: tuple[str, ...]
    issues: tuple[ComposeIssue, ...]

    @property
    def policy_compatible(self) -> bool:
        """服务是否没有策略问题，可以转换为运行规格。"""
        return not self.issues

    def as_dict(self) -> dict[str, Any]:
        """输出服务计划，不包含环境变量的实际值。"""
        return {
            "name": self.name,
            "image": self.image,
            "depends_on": list(self.depends_on),
            "environment_keys": list(self.environment_keys),
            "policy_compatible": self.policy_compatible,
            "issues": [issue.as_dict() for issue in self.issues],
        }


@dataclass(frozen=True, slots=True)
class ComposePlan:
    """整份 Compose 文件的检查结果。"""

    compose_file: str
    services: tuple[ComposeServicePlan, ...]
    issues: tuple[ComposeIssue, ...]

    @property
    def policy_compatible(self) -> bool:
        """全局问题和服务问题都为空时，整份计划才算兼容。"""
        return not self.issues and all(
            service.policy_compatible for service in self.services
        )

    @property
    def compatible_services(self) -> tuple[str, ...]:
        """返回通过检查、可作为受控依赖启动的服务名。"""
        return tuple(
            service.name
            for service in self.services
            if service.policy_compatible
        )

    def as_dict(self) -> dict[str, Any]:
        """输出可序列化的完整检查计划。"""
        return {
            "compose_file": self.compose_file,
            "policy_compatible": self.policy_compatible,
            "compatible_services": list(self.compatible_services),
            "services": [
                service.as_dict() for service in self.services
            ],
            "issues": [issue.as_dict() for issue in self.issues],
        }


@dataclass(frozen=True, slots=True)
class ComposeServiceRuntimeSpec:
    """静态检查后保留的最小运行规格。"""

    name: str
    image: str
    command: tuple[str, ...]
    entrypoint: tuple[str, ...]
    environment: Mapping[str, str]
    dependencies: tuple[ComposeDependency, ...] = ()
    healthcheck: ComposeHealthcheck | None = None
    restart_policy: str | None = None


class ComposePlanner:
    """Compose 文本到服务计划的纯静态解析器。"""

    def __init__(self) -> None:
        """创建解析日志器。"""
        self.logger = get_logger("agent.sandbox.compose")

    def inspect_text(
        self,
        content: str,
        *,
        compose_file: str,
    ) -> ComposePlan:
        """解析并静态检查 Compose YAML。

        限制文件大小、服务数量和名称格式；提取依赖条件并拒绝循环依赖。
        本方法不访问 Docker，也不启动任何服务。
        """
        self.logger.debug(
            "compose_parse_started",
            compose_file=compose_file,
            content_chars=len(content),
        )
        if not content.strip():
            raise SandboxError("Compose 文件为空")
        if len(content.encode("utf-8")) > 256 * 1024:
            raise SandboxError("Compose 文件超过 256KiB 上限")
        try:
            document = yaml.safe_load(content)
        except yaml.YAMLError as exc:
            raise SandboxError(f"Compose YAML 解析失败: {exc}") from exc
        if not isinstance(document, Mapping):
            raise SandboxError("Compose 顶层必须是对象")
        raw_services = document.get("services")
        if not isinstance(raw_services, Mapping) or not raw_services:
            raise SandboxError("Compose 缺少非空 services 对象")
        if len(raw_services) > 50:
            raise SandboxError("Compose 服务数量超过 50 个上限")

        global_issues: list[ComposeIssue] = []
        service_names: list[str] = []
        service_configs: dict[str, Any] = {}
        dependencies: dict[str, tuple[str, ...]] = {}
        dependency_conditions: dict[str, dict[str, str]] = {}
        for raw_name, raw_config in raw_services.items():
            name = str(raw_name)
            if (
                not isinstance(raw_name, str)
                or not _SERVICE_NAME.fullmatch(raw_name)
            ):
                global_issues.append(
                    ComposeIssue(
                        code="invalid_service_name",
                        message="服务名称非法",
                        service=name,
                    )
                )
                continue
            service_names.append(name)
            service_configs[name] = raw_config
            if not isinstance(raw_config, Mapping):
                global_issues.append(
                    ComposeIssue(
                        code="invalid_service",
                        message="服务配置必须是对象",
                        service=name,
                    )
                )
                dependencies[name] = ()
                continue
            deps = _depends_on(raw_config.get("depends_on"), name, global_issues)
            dependencies[name] = deps
            dependency_conditions[name] = _dependency_conditions(
                raw_config.get("depends_on")
            )

        for name, deps in dependencies.items():
            for dependency in deps:
                if dependency not in set(service_names):
                    global_issues.append(
                        ComposeIssue(
                            code="unknown_dependency",
                            message=f"引用了不存在的服务: {dependency}",
                            service=name,
                        )
                    )
        for service in _find_cycles(dependencies):
            global_issues.append(
                ComposeIssue(
                    code="dependency_cycle",
                    message="服务依赖存在循环",
                    service=service,
                )
            )

        services: list[ComposeServicePlan] = []
        for raw_name in service_names:
            raw_config = service_configs.get(raw_name)
            if not isinstance(raw_config, Mapping):
                services.append(
                    ComposeServicePlan(
                        name=raw_name,
                        image=None,
                        depends_on=(),
                        environment_keys=(),
                        issues=tuple(
                            issue
                            for issue in global_issues
                            if issue.service == raw_name
                        ),
                    )
                )
                continue
            issues = _inspect_service(raw_name, raw_config)
            issues.extend(
                issue
                for issue in global_issues
                if issue.service == raw_name
            )
            for dependency, condition in dependency_conditions.get(
                raw_name,
                {},
            ).items():
                dependency_config = service_configs.get(dependency)
                if (
                    condition == "service_healthy"
                    and (
                        not isinstance(dependency_config, Mapping)
                        or not _has_healthcheck(dependency_config)
                    )
                ):
                    # service_healthy 必须由同一文件显式声明 healthcheck。
                    issues.append(
                        ComposeIssue(
                            code="missing_dependency_healthcheck",
                            message=(
                                f"依赖 {dependency} 缺少显式 healthcheck，"
                                "不能使用 service_healthy"
                            ),
                            service=raw_name,
                        )
                    )
            image = raw_config.get("image")
            environment_keys = _environment_keys(
                raw_config.get("environment"),
                raw_name,
                issues,
            )
            services.append(
                ComposeServicePlan(
                    name=raw_name,
                    image=image if isinstance(image, str) else None,
                    depends_on=dependencies.get(raw_name, ()),
                    environment_keys=environment_keys,
                    issues=tuple(issues),
                )
            )

        plan = ComposePlan(
            compose_file=compose_file,
            services=tuple(services),
            issues=tuple(global_issues),
        )
        self.logger.debug(
            "compose_parse_finished",
            compose_file=compose_file,
            service_count=len(plan.services),
            compatible_service_count=len(plan.compatible_services),
            issue_count=len(plan.issues)
            + sum(len(service.issues) for service in plan.services),
            policy_compatible=plan.policy_compatible,
        )
        return plan

    def runtime_spec(
        self,
        content: str,
        *,
        compose_file: str,
        service_name: str,
    ) -> ComposeServiceRuntimeSpec:
        """为单个已兼容服务生成最小运行规格。"""
        plan = self.inspect_text(content, compose_file=compose_file)
        planned = next(
            (
                service
                for service in plan.services
                if service.name == service_name
            ),
            None,
        )
        if planned is None:
            raise SandboxError(f"Compose 中不存在服务: {service_name}")
        if not planned.policy_compatible:
            raise SandboxError(
                f"Compose 服务未通过静态策略检查: {service_name}"
            )
        document = yaml.safe_load(content)
        raw_config = document["services"][service_name]
        issues: list[ComposeIssue] = []
        environment = _environment_values(
            raw_config.get("environment"),
            service_name,
            issues,
        )
        command = _argv_value(
            raw_config.get("command"),
            service_name,
            "command",
            issues,
        )
        entrypoint = _argv_value(
            raw_config.get("entrypoint"),
            service_name,
            "entrypoint",
            issues,
        )
        healthcheck = _parse_healthcheck(
            raw_config.get("healthcheck"),
            service_name,
            issues,
        )
        restart_policy = _parse_restart_policy(
            raw_config.get("restart"),
            service_name,
            issues,
        )
        if issues:
            raise SandboxError(
                "Compose 服务运行规格未通过检查"
            )
        assert planned.image is not None
        return ComposeServiceRuntimeSpec(
            name=service_name,
            image=planned.image,
            command=command,
            entrypoint=entrypoint,
            environment=environment,
            dependencies=tuple(
                ComposeDependency(
                    name=dependency,
                    condition=condition,
                )
                for dependency, condition in _dependency_conditions(
                    raw_config.get("depends_on")
                ).items()
            ),
            healthcheck=healthcheck,
            restart_policy=restart_policy,
        )

    def runtime_specs(
        self,
        content: str,
        *,
        compose_file: str,
        service_name: str,
    ) -> tuple[ComposeServiceRuntimeSpec, ...]:
        """按依赖拓扑顺序返回目标服务及其依赖的运行规格。"""
        plan = self.inspect_text(content, compose_file=compose_file)
        services = {service.name: service for service in plan.services}
        target = services.get(service_name)
        if target is None:
            raise SandboxError(f"Compose 中不存在服务: {service_name}")
        if not target.policy_compatible:
            raise SandboxError(
                f"Compose 服务未通过静态策略检查: {service_name}"
            )

        ordered: list[str] = []
        visited: set[str] = set()

        def visit(name: str) -> None:
            """深度优先访问依赖并检测兼容性，最终生成依赖优先顺序。"""
            if name in visited:
                return
            service = services.get(name)
            if service is None:
                raise SandboxError(f"Compose 依赖服务不存在: {name}")
            if not service.policy_compatible:
                raise SandboxError(
                    f"Compose 依赖服务未通过静态策略检查: {name}"
                )
            for dependency in service.depends_on:
                visit(dependency)
            visited.add(name)
            ordered.append(name)

        visit(service_name)
        self.logger.debug(
            "compose_start_order_resolved",
            compose_file=compose_file,
            requested_service=service_name,
            ordered_services=ordered,
        )
        return tuple(
            self.runtime_spec(
                content,
                compose_file=compose_file,
                service_name=name,
            )
            for name in ordered
        )


def _inspect_service(
    name: str,
    config: Mapping[str, Any],
) -> list[ComposeIssue]:
    """检查单个服务的宿主机暴露面。"""
    issues: list[ComposeIssue] = []

    def add(code: str, message: str) -> None:
        """为当前服务追加一条带稳定 code 的问题。"""
        issues.append(
            ComposeIssue(code=code, message=message, service=name)
        )

    if config.get("build") is not None:
        # 构建逻辑必须走 ProjectImageBuilder，不能在 Compose 中隐式执行。
        add("unsupported_build", "当前计划不接受 Compose build 服务")

    image = config.get("image")
    if not isinstance(image, str) or not image.strip():
        add("missing_image", "服务必须声明固定 digest 镜像")
    elif (
        "$" in image
        or (
            not image.startswith("sha256:")
            and "@sha256:" not in image
        )
    ):
        add("unpinned_image", "服务镜像必须固定到 digest")

    if config.get("privileged") is True:
        add("privileged", "禁止 privileged 服务")
    if config.get("cap_add"):
        add("capabilities", "禁止额外 Linux Capabilities")
    if config.get("devices"):
        add("devices", "禁止设备映射")
    if config.get("ports"):
        # 不向宿主机开放端口，避免容器成为外部入口。
        add("ports", "禁止宿主机端口映射")
    if config.get("env_file"):
        add("env_file", "禁止 env_file 隐式加载凭据")
    if config.get("secrets") or config.get("configs"):
        add("secrets", "当前计划不接受 Compose secrets/configs")
    if config.get("extra_hosts"):
        add("extra_hosts", "禁止修改容器 hosts 映射")
    _parse_restart_policy(config.get("restart"), name, issues)

    volumes = config.get("volumes")
    if volumes:
        add("volumes", "当前计划不接受任何持久化或宿主机卷")

    security_options = config.get("security_opt") or ()
    if isinstance(security_options, (list, tuple)):
        lowered = " ".join(str(item).lower() for item in security_options)
        if any(option in lowered for option in _UNSAFE_SECURITY_OPTIONS):
            add("security_opt", "禁止关闭 seccomp、AppArmor 或 SELinux")

    network_mode = config.get("network_mode")
    if network_mode not in {None, "none"}:
        add("network_mode", "禁止指定 host/container 等网络模式")

    for key in ("pid", "ipc", "uts", "userns_mode"):
        value = config.get(key)
        if value not in {None, "private"}:
            add("host_namespace", f"禁止设置 {key}={value}")

    for field in ("command", "entrypoint"):
        _argv_value(
            config.get(field),
            name,
            field,
            issues,
        )
    _parse_healthcheck(config.get("healthcheck"), name, issues)

    return issues


def _depends_on(
    raw: Any,
    service: str,
    issues: list[ComposeIssue],
) -> tuple[str, ...]:
    """解析 depends_on 列表/映射，并拒绝不支持的依赖选项。"""
    if raw is None:
        return ()
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return tuple(dict.fromkeys(raw))
    if isinstance(raw, Mapping):
        dependencies: list[str] = []
        invalid = False
        for raw_dependency, options in raw.items():
            if not isinstance(raw_dependency, str):
                invalid = True
                continue
            if options is None:
                dependencies.append(raw_dependency)
                continue
            if not isinstance(options, Mapping):
                invalid = True
                continue
            condition = options.get("condition", "service_started")
            if condition not in {
                "service_started",
                "service_healthy",
                "service_completed_successfully",
            }:
                issues.append(
                    ComposeIssue(
                        code="unsupported_dependency_condition",
                        message=(
                            f"依赖 {raw_dependency} 使用了尚未支持的"
                            f" condition={condition}"
                        ),
                        service=service,
                    )
                )
            if options.get("required") is False:
                issues.append(
                    ComposeIssue(
                        code="unsupported_dependency_option",
                        message=(
                            f"依赖 {raw_dependency} 暂不支持 required=false"
                        ),
                        service=service,
                    )
                )
            if options.get("restart") is True:
                issues.append(
                    ComposeIssue(
                        code="unsupported_dependency_option",
                        message=(
                            f"依赖 {raw_dependency} 暂不支持 restart=true"
                        ),
                        service=service,
                    )
                )
            dependencies.append(raw_dependency)
        if not invalid:
            return tuple(dict.fromkeys(dependencies))
    issues.append(
        ComposeIssue(
            code="invalid_depends_on",
            message="depends_on 必须是服务名列表或映射",
            service=service,
        )
    )
    return ()


def _environment_keys(
    raw: Any,
    service: str,
    issues: list[ComposeIssue],
) -> tuple[str, ...]:
    """只提取环境变量名称，避免计划输出泄露值。"""
    values = _environment_values(raw, service, issues)
    return tuple(sorted(values))


def _environment_values(
    raw: Any,
    service: str,
    issues: list[ComposeIssue],
) -> dict[str, str]:
    """解析显式环境变量，拒绝隐式继承宿主环境和动态插值。"""
    if raw is None:
        return {}
    result: dict[str, str] = {}
    if isinstance(raw, Mapping):
        for raw_key, raw_value in raw.items():
            key = str(raw_key)
            if raw_value is None:
                issues.append(
                    ComposeIssue(
                        code="host_environment",
                        message=f"环境变量 {key} 不能隐式继承宿主环境",
                        service=service,
                    )
                )
                continue
            _store_environment(
                result,
                key,
                raw_value,
                service,
                issues,
            )
    elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        for item in raw:
            if "=" not in item:
                issues.append(
                    ComposeIssue(
                        code="host_environment",
                        message=f"环境变量 {item} 不能隐式继承宿主环境",
                        service=service,
                    )
                )
                continue
            key, value = item.split("=", 1)
            _store_environment(
                result,
                key,
                value,
                service,
                issues,
            )
    else:
        issues.append(
            ComposeIssue(
                code="invalid_environment",
                message="environment 必须是映射或名称列表",
                service=service,
            )
        )
    return result


def _store_environment(
    target: dict[str, str],
    key: str,
    raw_value: Any,
    service: str,
    issues: list[ComposeIssue],
) -> None:
    """校验并保存单个环境变量值。"""
    if not _ENV_NAME.fullmatch(key):
        issues.append(
            ComposeIssue(
                code="invalid_environment",
                message=f"环境变量名称非法: {key}",
                service=service,
            )
        )
        return
    if isinstance(raw_value, (Mapping, list, tuple)):
        issues.append(
            ComposeIssue(
                code="invalid_environment",
                message=f"环境变量 {key} 的值必须是标量",
                service=service,
            )
        )
        return
    if isinstance(raw_value, bool):
        value = "true" if raw_value else "false"
    else:
        value = str(raw_value)
    if (
        "$" in value
        or "\x00" in value
        or "\n" in value
    ):
        issues.append(
            ComposeIssue(
                code="dynamic_environment",
                message=f"环境变量 {key} 不允许动态插值或控制字符",
                service=service,
            )
        )
        return
    target[key] = value


def _argv_value(
    raw: Any,
    service: str,
    field: str,
    issues: list[ComposeIssue],
) -> tuple[str, ...]:
    """要求 command/entrypoint 使用显式 argv 数组，避免 shell 注入。"""
    if raw is None:
        return ()
    if (
        isinstance(raw, list)
        and raw
        and all(
            isinstance(item, str)
            and item
            and "\x00" not in item
            and "\n" not in item
            for item in raw
        )
    ):
        return tuple(raw)
    issues.append(
        ComposeIssue(
            code=f"invalid_{field}",
            message=f"{field} 必须是非空 argv 字符串数组",
            service=service,
        )
    )
    return ()


def _dependency_conditions(raw: Any) -> dict[str, str]:
    """提取每项依赖的启动条件，默认 service_started。"""
    if raw is None:
        return {}
    if isinstance(raw, list):
        return {
            item: "service_started"
            for item in raw
            if isinstance(item, str)
        }
    if isinstance(raw, Mapping):
        result: dict[str, str] = {}
        for dependency, options in raw.items():
            if not isinstance(dependency, str):
                continue
            condition = (
                options.get("condition", "service_started")
                if isinstance(options, Mapping)
                else "service_started"
            )
            result[dependency] = str(condition)
        return result
    return {}


def _has_healthcheck(config: Mapping[str, Any]) -> bool:
    """判断服务是否声明了非 NONE 的 healthcheck。"""
    raw = config.get("healthcheck")
    if not isinstance(raw, Mapping) or raw.get("disable") is True:
        return False
    test = raw.get("test")
    if test == ["NONE"] or test == "NONE":
        return False
    return test is not None


def _parse_healthcheck(
    raw: Any,
    service: str,
    issues: list[ComposeIssue],
) -> ComposeHealthcheck | None:
    """解析并限制健康检查命令、时长和重试次数。"""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        issues.append(
            ComposeIssue(
                code="invalid_healthcheck",
                message="healthcheck 必须是对象",
                service=service,
            )
        )
        return None
    if raw.get("disable") is True:
        return None
    raw_test = raw.get("test")
    if raw_test == "NONE":
        return None
    command: str | None = None
    if isinstance(raw_test, str):
        command = raw_test
    elif isinstance(raw_test, list) and raw_test:
        if raw_test == ["NONE"]:
            return None
        if raw_test[0] == "CMD":
            parts = raw_test[1:]
            if parts and all(
                isinstance(part, str) and part for part in parts
            ):
                command = shlex.join(parts)
        elif (
            raw_test[0] == "CMD-SHELL"
            and len(raw_test) == 2
            and isinstance(raw_test[1], str)
        ):
            command = raw_test[1]
    if (
        not isinstance(command, str)
        or not command.strip()
        or len(command) > 2048
        or "\x00" in command
        or "\n" in command
        or "\r" in command
    ):
        issues.append(
            ComposeIssue(
                code="invalid_healthcheck",
                message="healthcheck.test 必须是非空 CMD/CMD-SHELL 命令",
                service=service,
            )
        )
        return None

    interval = _duration_seconds(
        raw.get("interval", "30s"),
        service=service,
        field="interval",
        issues=issues,
        allow_zero=False,
    )
    timeout = _duration_seconds(
        raw.get("timeout", "30s"),
        service=service,
        field="timeout",
        issues=issues,
        allow_zero=False,
    )
    start_period = _duration_seconds(
        raw.get("start_period", "0s"),
        service=service,
        field="start_period",
        issues=issues,
        allow_zero=True,
    )
    retries = raw.get("retries", 3)
    if (
        isinstance(retries, bool)
        or not isinstance(retries, int)
        or not 1 <= retries <= 100
    ):
        issues.append(
            ComposeIssue(
                code="invalid_healthcheck",
                message="healthcheck.retries 必须是 1 到 100 的整数",
                service=service,
            )
        )
        retries = 3
    if interval is None or timeout is None or start_period is None:
        return None
    return ComposeHealthcheck(
        command=command,
        interval_seconds=interval,
        timeout_seconds=timeout,
        retries=retries,
        start_period_seconds=start_period,
    )


def _duration_seconds(
    raw: Any,
    *,
    service: str,
    field: str,
    issues: list[ComposeIssue],
    allow_zero: bool,
) -> float | None:
    """解析 Compose 时长格式并限制在 0 到 86400 秒内。"""
    seconds: float | None = None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        seconds = float(raw)
    elif isinstance(raw, str):
        match = _DURATION.fullmatch(raw.strip())
        if match:
            value = float(match.group(1))
            multiplier = {
                "ms": 0.001,
                "s": 1.0,
                "m": 60.0,
                "h": 3600.0,
            }[match.group(2)]
            seconds = value * multiplier
    if (
        seconds is None
        or seconds > 86_400
        or (seconds == 0 and not allow_zero)
        or seconds < 0
    ):
        issues.append(
            ComposeIssue(
                code="invalid_healthcheck",
                message=f"healthcheck.{field} 时长非法",
                service=service,
            )
        )
        return None
    return seconds


def _parse_restart_policy(
    raw: Any,
    service: str,
    issues: list[ComposeIssue],
) -> str | None:
    """只允许不重启或 on-failure:1..5，拒绝无限重启。"""
    if raw is None or raw is False or raw == "no":
        return None
    if isinstance(raw, str):
        match = re.fullmatch(r"on-failure:([1-5])", raw.strip())
        if match:
            return f"on-failure:{match.group(1)}"
    issues.append(
        ComposeIssue(
            code="unsupported_restart",
            message=(
                "仅支持 on-failure:N（N=1..5）或 no，"
                "拒绝无限或常驻重启"
            ),
            service=service,
        )
    )
    return None


def _find_cycles(
    dependencies: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """用三色 DFS 找出所有循环依赖节点。"""
    visiting: set[str] = set()
    visited: set[str] = set()
    cycle_nodes: set[str] = set()
    stack: list[str] = []

    def visit(node: str) -> None:
        """用递归栈识别循环依赖节点。"""
        if node in visiting:
            start = stack.index(node)
            cycle_nodes.update(stack[start:])
            return
        if node in visited:
            return
        visiting.add(node)
        stack.append(node)
        for dependency in dependencies.get(node, ()):
            visit(dependency)
        stack.pop()
        visiting.remove(node)
        visited.add(node)

    for node in dependencies:
        visit(node)
    return tuple(sorted(cycle_nodes))
