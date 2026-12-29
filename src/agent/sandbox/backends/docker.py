from __future__ import annotations

import os
import selectors
import shutil
import subprocess
import time

from agent.domain.execution import WorkspaceMode
from agent.utils.exceptions import SandboxPolicyError, SandboxUnavailableError

from ..output_collector import OutputCollector
from ..types import (
    ComposeServiceSpec,
    ContainerRuntimeStatus,
    DockerExecutionResult,
    ImageBuildResult,
    SandboxSpec,
)
from .base import SandboxBackend


class DockerBackend(SandboxBackend):
    def available(self) -> bool:
        if shutil.which("docker") is None:
            return False
        try:
            result = subprocess.run(
                ["docker", "info"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def image_exists(self, image: str) -> bool:
        try:
            result = subprocess.run(
                ["docker", "image", "inspect", image],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def pull_image(self, image: str) -> None:
        try:
            result = subprocess.run(
                ["docker", "pull", image],
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxUnavailableError(f"拉取镜像失败: {exc}") from exc
        if result.returncode != 0:
            raise SandboxUnavailableError(
                f"拉取镜像失败: {result.stderr.strip() or result.stdout.strip()}"
            )

    def create(self, spec: SandboxSpec) -> str:
        command = build_docker_create_command(spec)
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxUnavailableError(f"创建沙箱失败: {exc}") from exc
        if result.returncode != 0:
            raise SandboxUnavailableError(
                f"创建沙箱失败: {result.stderr.strip() or result.stdout.strip()}"
            )
        container_id = result.stdout.strip()
        if not container_id:
            raise SandboxUnavailableError("Docker 未返回 container id")
        return container_id

    def start(self, container_id: str) -> None:
        try:
            result = subprocess.run(
                ["docker", "start", container_id],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxUnavailableError(f"启动沙箱失败: {exc}") from exc
        if result.returncode != 0:
            raise SandboxUnavailableError(
                f"启动沙箱失败: {result.stderr.strip() or result.stdout.strip()}"
            )

    def exec_command(
        self,
        container_id: str,
        *,
        command: tuple[str, ...],
        cwd: str,
        timeout_seconds: int,
        output_bytes: int,
    ) -> DockerExecutionResult:
        return self._run_streaming(
            [
                "docker",
                "exec",
                "--workdir",
                cwd,
                container_id,
                *command,
            ],
            kill_container_id=container_id,
            timeout_seconds=timeout_seconds,
            output_bytes=output_bytes,
        )

    def _run_streaming(
        self,
        command_args: list[str],
        *,
        kill_container_id: str | None = None,
        timeout_seconds: int,
        output_bytes: int,
    ) -> DockerExecutionResult:
        return self._run_process(
            command_args,
            kill_container_id=kill_container_id,
            timeout_seconds=timeout_seconds,
            output_bytes=output_bytes,
        )

    def _run_process(
        self,
        command_args: list[str],
        *,
        kill_container_id: str | None = None,
        timeout_seconds: int,
        output_bytes: int,
    ) -> DockerExecutionResult:
        started = time.monotonic()
        collector = OutputCollector(output_bytes)
        process = subprocess.Popen(
            command_args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        assert process.stdout is not None
        assert process.stderr is not None
        selector = selectors.DefaultSelector()
        os.set_blocking(process.stdout.fileno(), False)
        os.set_blocking(process.stderr.fileno(), False)
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        deadline = started + timeout_seconds
        timed_out = False
        output_truncated = False
        try:
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    if kill_container_id:
                        self._kill_container(kill_container_id)
                    break
                events = selector.select(timeout=min(remaining, 0.2))
                for key, _ in events:
                    try:
                        data = os.read(key.fd, 8192)
                    except BlockingIOError:
                        continue
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    if key.data == "stdout":
                        accepted = collector.add_stdout(data)
                    else:
                        accepted = collector.add_stderr(data)
                    if not accepted:
                        output_truncated = True
                        if kill_container_id:
                            self._kill_container(kill_container_id)
                        break
                if output_truncated:
                    break

            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        finally:
            selector.close()
            process.stdout.close()
            process.stderr.close()

        duration_ms = int((time.monotonic() - started) * 1000)
        exit_code = None
        if not timed_out and not output_truncated:
            exit_code = process.returncode
        return DockerExecutionResult(
            exit_code=exit_code,
            stdout=bytes(collector.stdout),
            stderr=bytes(collector.stderr),
            timed_out=timed_out,
            output_truncated=output_truncated,
            duration_ms=duration_ms,
        )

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
        command = [
            "docker",
            "buildx",
            "build",
            "--load",
            "--network",
            "none",
            "--pull=false",
            "--progress",
            "plain",
        ]
        if builder and builder != "default":
            command.extend(["--builder", builder])
        command.extend(
            [
                "--file",
                dockerfile,
                "--tag",
                tag,
                context_dir,
            ]
        )
        execution = self._run_process(
            command,
            timeout_seconds=timeout_seconds,
            output_bytes=output_bytes,
        )
        if execution.timed_out or execution.output_truncated or execution.exit_code != 0:
            raise SandboxUnavailableError(
                "构建镜像失败: "
                + (
                    execution.stderr.decode("utf-8", errors="replace")
                    or execution.stdout.decode("utf-8", errors="replace")
                    or f"exit_code={execution.exit_code}"
                ).strip()
            )
        image_id = self.image_id(tag)
        if not image_id:
            raise SandboxUnavailableError("构建完成但无法读取 image id")
        return ImageBuildResult(
            tag=tag,
            image_id=image_id,
            stdout=execution.stdout.decode("utf-8", errors="replace"),
            stderr=execution.stderr.decode("utf-8", errors="replace"),
            timed_out=False,
            output_truncated=False,
            duration_ms=execution.duration_ms,
        )

    def image_id(self, image: str) -> str | None:
        try:
            result = subprocess.run(
                [
                    "docker",
                    "image",
                    "inspect",
                    "--format",
                    "{{.Id}}",
                    image,
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        value = result.stdout.strip()
        return value if value.startswith("sha256:") else None

    def remove_image(self, image: str) -> None:
        try:
            subprocess.run(
                ["docker", "image", "rm", "-f", image],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return

    def network_is_internal(self, name: str) -> bool:
        return self._network_internal_state(name) is True

    def _network_internal_state(self, name: str) -> bool | None:
        try:
            result = subprocess.run(
                [
                    "docker",
                    "network",
                    "inspect",
                    "--format",
                    "{{.Internal}}",
                    name,
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip().lower() == "true"

    def ensure_internal_network(
        self,
        name: str,
        *,
        labels: dict[str, str],
    ) -> None:
        if self.network_is_internal(name):
            return
        existing = self._network_internal_state(name)
        if existing is False:
            raise SandboxPolicyError(
                "同名 Docker 网络存在但未启用 Internal 隔离"
            )
        command = ["docker", "network", "create", "--internal"]
        for key in sorted(labels):
            command.extend(["--label", f"{key}={labels[key]}"])
        command.append(name)
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxUnavailableError(
                f"创建内部网络失败: {exc}"
            ) from exc
        if result.returncode != 0 and not self.network_is_internal(name):
            raise SandboxUnavailableError(
                "创建内部网络失败: "
                + (result.stderr.strip() or result.stdout.strip())
            )

    def ensure_external_network(
        self,
        name: str,
        *,
        labels: dict[str, str],
    ) -> None:
        existing = self._network_internal_state(name)
        if existing is False:
            return
        if existing is True:
            raise SandboxPolicyError(
                "managed proxy 的外部网络不能是 internal 网络"
            )
        command = ["docker", "network", "create"]
        for key in sorted(labels):
            command.extend(["--label", f"{key}={labels[key]}"])
        command.append(name)
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxUnavailableError(
                f"创建代理外部网络失败: {exc}"
            ) from exc
        if (
            result.returncode != 0
            and self._network_internal_state(name) is not False
        ):
            raise SandboxUnavailableError(
                "创建代理外部网络失败: "
                + (result.stderr.strip() or result.stdout.strip())
            )

    def list_networks(
        self,
        *,
        label_key: str,
        label_value: str,
    ) -> tuple[str, ...]:
        try:
            result = subprocess.run(
                [
                    "docker",
                    "network",
                    "ls",
                    "-q",
                    "--filter",
                    f"label={label_key}={label_value}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ()
        if result.returncode != 0:
            return ()
        return tuple(
            line.strip()
            for line in result.stdout.splitlines()
            if line.strip()
        )

    def remove_network(self, name: str) -> None:
        try:
            subprocess.run(
                ["docker", "network", "rm", name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return

    def connect_container(
        self,
        container_id: str,
        network_name: str,
        *,
        alias: str | None = None,
        allow_external: bool = False,
    ) -> None:
        network_state = self._network_internal_state(network_name)
        if network_state is None or (
            allow_external and network_state
        ) or (not allow_external and not network_state):
            raise SandboxPolicyError(
                "容器网络类型不符合受控连接要求"
            )
        command = ["docker", "network", "connect"]
        if alias:
            command.extend(["--alias", alias])
        command.extend([network_name, container_id])
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxUnavailableError(
                f"连接内部网络失败: {exc}"
            ) from exc
        if result.returncode != 0:
            stderr = result.stderr.strip()
            if "already exists" not in stderr.lower():
                raise SandboxUnavailableError(
                    f"连接内部网络失败: {stderr}"
                )

    def create_service(self, spec: ComposeServiceSpec) -> str:
        if not self.network_is_internal(spec.network_name):
            raise SandboxPolicyError(
                "Compose 服务只能使用受控 internal Docker 网络"
            )
        command = build_docker_service_command(spec)
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxUnavailableError(
                f"创建 Compose 服务容器失败: {exc}"
            ) from exc
        if result.returncode != 0:
            raise SandboxUnavailableError(
                "创建 Compose 服务容器失败: "
                + (result.stderr.strip() or result.stdout.strip())
            )
        container_id = result.stdout.strip()
        if not container_id:
            raise SandboxUnavailableError(
                "Docker 未返回 Compose 服务容器 ID"
            )
        return container_id

    def service_health(self, container_id: str) -> str | None:
        try:
            result = subprocess.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    (
                        "{{if .State.Health}}"
                        "{{.State.Health.Status}}"
                        "{{else}}none{{end}}"
                    ),
                    container_id,
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip().lower() or None

    def service_status(
        self,
        container_id: str,
    ) -> ContainerRuntimeStatus | None:
        try:
            result = subprocess.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{.State.Running}}|{{.State.ExitCode}}",
                    container_id,
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        parts = result.stdout.strip().split("|", 1)
        if len(parts) != 2:
            return None
        running = parts[0].lower() == "true"
        try:
            exit_code = int(parts[1])
        except ValueError:
            exit_code = None
        return ContainerRuntimeStatus(
            running=running,
            exit_code=exit_code,
        )

    def remove(self, container_id: str) -> None:
        try:
            subprocess.run(
                ["docker", "rm", "-f", container_id],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return

    def list_containers(
        self,
        *,
        label_key: str,
        label_value: str,
    ) -> tuple[str, ...]:
        try:
            result = subprocess.run(
                [
                    "docker",
                    "ps",
                    "-aq",
                    "--filter",
                    f"label={label_key}={label_value}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ()
        if result.returncode != 0:
            return ()
        return tuple(
            line.strip()
            for line in result.stdout.splitlines()
            if line.strip()
        )

    def _kill_container(self, container_id: str) -> None:
        try:
            subprocess.run(
                ["docker", "kill", container_id],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return

def build_docker_create_command(
    spec: SandboxSpec,
    *,
    run_user: str | None = None,
) -> list[str]:
    constraints = spec.constraints
    if constraints.network_enabled:
        if not spec.network_name or not spec.proxy_url:
            raise SandboxPolicyError(
                "启用网络时必须提供 internal network 和受控代理 URL"
            )
        network_name = spec.network_name
    elif spec.additional_networks:
        network_name = spec.additional_networks[0]
    else:
        network_name = "none"

    user = run_user or _default_user()
    workdir = _container_workdir(spec.cwd)
    readonly_workspace = (
        constraints.workspace_mode is WorkspaceMode.READ_ONLY
    )
    mount = (
        f"type=bind,source={spec.workspace_host_path},target=/workspace"
        + (",readonly" if readonly_workspace else "")
    )

    command: list[str] = [
        "docker",
        "create",
        "--name",
        spec.container_name,
        "--network",
        network_name,
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--init",
        "--user",
        user,
        "--workdir",
        workdir,
        "--mount",
        mount,
    ]
    if constraints.network_enabled:
        proxy = spec.proxy_url
        assert proxy is not None
        proxy_env = {
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": proxy,
            "ALL_PROXY": proxy,
            "NO_PROXY": "localhost,127.0.0.1",
            "http_proxy": proxy,
            "https_proxy": proxy,
            "all_proxy": proxy,
            "no_proxy": "localhost,127.0.0.1",
        }
        for key, value in proxy_env.items():
            command.extend(["--env", f"{key}={value}"])
    for extra_mount in spec.extra_mounts:
        if not extra_mount.readonly:
            raise SandboxPolicyError("附加挂载必须为只读")
        if not extra_mount.target.startswith("/skills/") or ".." in extra_mount.target:
            raise SandboxPolicyError("非法附加挂载目标")
        source = os.path.realpath(extra_mount.source)
        if not os.path.isdir(source):
            raise SandboxPolicyError("附加挂载源目录不存在")
        command.extend(
            [
                "--mount",
                (
                    f"type=bind,source={source},"
                    f"target={extra_mount.target},readonly"
                ),
            ]
        )
    for key in sorted(spec.labels):
        command.extend(["--label", f"{key}={spec.labels[key]}"])
    resources = constraints.resources
    if resources.pids_limit is not None:
        command.extend(["--pids-limit", str(resources.pids_limit)])
    if resources.memory_mb is not None:
        command.extend(["--memory", f"{resources.memory_mb}m"])
    if resources.cpus is not None:
        command.extend(["--cpus", str(resources.cpus)])

    command.append(spec.image)
    command.extend(spec.command)
    return command


def build_docker_service_command(
    spec: ComposeServiceSpec,
) -> list[str]:
    for key, value in spec.environment.items():
        if (
            not key
            or "=" in key
            or "\x00" in key
            or "\x00" in value
            or "\n" in value
        ):
            raise SandboxPolicyError(
                "Compose 服务环境变量包含非法字符"
            )
    command: list[str] = [
        "docker",
        "create",
        "--name",
        spec.container_name,
        "--network",
        spec.network_name,
        "--network-alias",
        spec.service_name,
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--init",
        "--user",
        _default_user(),
    ]
    resources = spec.resources
    if resources.pids_limit is not None:
        command.extend(["--pids-limit", str(resources.pids_limit)])
    if resources.memory_mb is not None:
        command.extend(["--memory", f"{resources.memory_mb}m"])
    if resources.cpus is not None:
        command.extend(["--cpus", str(resources.cpus)])
    for key in sorted(spec.environment):
        command.extend(["--env", f"{key}={spec.environment[key]}"])
    for key in sorted(spec.labels):
        command.extend(["--label", f"{key}={spec.labels[key]}"])
    for mount in spec.trusted_mounts:
        if not mount.readonly:
            raise SandboxPolicyError("受控文件挂载必须为只读")
        if (
            not mount.target.startswith("/agent-proxy/")
            or ".." in mount.target
        ):
            raise SandboxPolicyError("受控文件挂载目标非法")
        source = os.path.realpath(mount.source)
        if not os.path.isfile(source):
            raise SandboxPolicyError("受控文件挂载源不存在")
        command.extend(
            [
                "--mount",
                (
                    f"type=bind,source={source},"
                    f"target={mount.target},readonly"
                ),
            ]
        )
    if spec.healthcheck is not None:
        healthcheck = spec.healthcheck
        command.extend(["--health-cmd", healthcheck.command])
        command.extend(
            [
                "--health-interval",
                _docker_duration(healthcheck.interval_seconds),
                "--health-timeout",
                _docker_duration(healthcheck.timeout_seconds),
                "--health-retries",
                str(healthcheck.retries),
            ]
        )
        if healthcheck.start_period_seconds > 0:
            command.extend(
                [
                    "--health-start-period",
                    _docker_duration(healthcheck.start_period_seconds),
                ]
            )
    if spec.restart_policy is not None:
        command.extend(["--restart", spec.restart_policy])
    if spec.entrypoint:
        command.extend(["--entrypoint", spec.entrypoint[0]])
    command.append(spec.image)
    if spec.entrypoint:
        command.extend(spec.entrypoint[1:])
    command.extend(spec.command)
    return command


def _default_user() -> str:
    if hasattr(os, "getuid") and hasattr(os, "getgid"):
        uid = os.getuid()
        gid = os.getgid()
        if uid != 0:
            return f"{uid}:{gid}"
    return "65532:65532"


def _docker_duration(seconds: float) -> str:
    if seconds >= 1 and float(seconds).is_integer():
        return f"{int(seconds)}s"
    return f"{max(1, round(seconds * 1000))}ms"


def _container_workdir(cwd: str) -> str:
    normalized = cwd.strip("/")
    if not normalized or normalized == ".":
        return "/workspace"
    parts = [part for part in normalized.split("/") if part]
    if any(part == ".." for part in parts):
        raise SandboxPolicyError("cwd 不允许包含父目录")
    return "/workspace/" + "/".join(parts)
