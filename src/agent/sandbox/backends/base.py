"""沙箱执行后端的抽象接口。

Runner 和 Manager 只依赖该接口；Docker、远程沙箱等具体实现负责把已编译
的约束转成真实资源和进程调用。后端不得自行扩大 Security Manager 给出的
授权范围。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..types import (
    ComposeServiceSpec,
    ContainerRuntimeStatus,
    DockerExecutionResult,
    ImageBuildResult,
    SandboxSpec,
)


class SandboxBackend(ABC):
    """容器、网络、镜像和服务执行后端契约。"""

    @abstractmethod
    def available(self) -> bool:
        """返回后端当前是否可用；CLI 和后端检查必须 fail closed。"""
        raise NotImplementedError

    @abstractmethod
    def image_exists(self, image: str) -> bool:
        """检查本地是否已有指定固定镜像。"""
        raise NotImplementedError

    @abstractmethod
    def pull_image(self, image: str) -> None:
        """拉取已通过 Registry 策略校验的镜像。"""
        raise NotImplementedError

    @abstractmethod
    def create(self, spec: SandboxSpec) -> str:
        """创建但尚未启动容器，返回后端资源 ID。"""
        raise NotImplementedError

    @abstractmethod
    def start(self, container_id: str) -> None:
        """启动已经创建的容器。"""
        raise NotImplementedError

    @abstractmethod
    def exec_command(
        self,
        container_id: str,
        *,
        command: tuple[str, ...],
        cwd: str,
        timeout_seconds: int,
        output_bytes: int,
    ) -> DockerExecutionResult:
        """在运行中的容器内执行命令并收集有界输出。"""
        raise NotImplementedError

    @abstractmethod
    def remove(self, container_id: str) -> None:
        """强制删除容器及其临时资源；清理应尽量幂等。"""
        raise NotImplementedError

    @abstractmethod
    def list_containers(
        self,
        *,
        label_key: str,
        label_value: str,
    ) -> tuple[str, ...]:
        """按 Agent 标签查找遗留容器，用于启动恢复和孤儿清理。"""
        raise NotImplementedError

    @abstractmethod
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
        """使用已过滤的上下文执行受控镜像构建。"""
        raise NotImplementedError

    @abstractmethod
    def image_id(self, image: str) -> str | None:
        """返回固定镜像对应的本地 digest。"""
        raise NotImplementedError

    @abstractmethod
    def remove_image(self, image: str) -> None:
        """删除本次受控构建创建的临时镜像。"""
        raise NotImplementedError

    @abstractmethod
    def network_is_internal(self, name: str) -> bool:
        """确认网络没有外部出口。"""
        raise NotImplementedError

    @abstractmethod
    def ensure_internal_network(
        self,
        name: str,
        *,
        labels: dict[str, str],
    ) -> None:
        """确保受控内部网络存在并带 Agent 标签。"""
        raise NotImplementedError

    @abstractmethod
    def ensure_external_network(
        self,
        name: str,
        *,
        labels: dict[str, str],
    ) -> None:
        """确保经授权的代理/外部网络存在。"""
        raise NotImplementedError

    @abstractmethod
    def list_networks(
        self,
        *,
        label_key: str,
        label_value: str,
    ) -> tuple[str, ...]:
        """按标签列出可清理的网络。"""
        raise NotImplementedError

    @abstractmethod
    def remove_network(self, name: str) -> None:
        """删除没有残留容器的 Agent 网络。"""
        raise NotImplementedError

    @abstractmethod
    def connect_container(
        self,
        container_id: str,
        network_name: str,
        *,
        alias: str | None = None,
        allow_external: bool = False,
    ) -> None:
        """连接容器到网络；没有显式外部授权时不得连接外部网络。"""
        raise NotImplementedError

    @abstractmethod
    def create_service(self, spec: ComposeServiceSpec) -> str:
        """创建受控 Compose 依赖服务容器。"""
        raise NotImplementedError

    @abstractmethod
    def service_health(self, container_id: str) -> str | None:
        """返回服务健康状态或 None。"""
        raise NotImplementedError

    @abstractmethod
    def service_status(
        self,
        container_id: str,
    ) -> ContainerRuntimeStatus | None:
        """返回服务是否运行及退出码。"""
        raise NotImplementedError
