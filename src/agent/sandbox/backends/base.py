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
    @abstractmethod
    def available(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    def image_exists(self, image: str) -> bool:
        raise NotImplementedError

    @abstractmethod
    def pull_image(self, image: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def create(self, spec: SandboxSpec) -> str:
        raise NotImplementedError

    @abstractmethod
    def start(self, container_id: str) -> None:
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
        raise NotImplementedError

    @abstractmethod
    def remove(self, container_id: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def list_containers(
        self,
        *,
        label_key: str,
        label_value: str,
    ) -> tuple[str, ...]:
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
        raise NotImplementedError

    @abstractmethod
    def image_id(self, image: str) -> str | None:
        raise NotImplementedError

    @abstractmethod
    def remove_image(self, image: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def network_is_internal(self, name: str) -> bool:
        raise NotImplementedError

    @abstractmethod
    def ensure_internal_network(
        self,
        name: str,
        *,
        labels: dict[str, str],
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def ensure_external_network(
        self,
        name: str,
        *,
        labels: dict[str, str],
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def list_networks(
        self,
        *,
        label_key: str,
        label_value: str,
    ) -> tuple[str, ...]:
        raise NotImplementedError

    @abstractmethod
    def remove_network(self, name: str) -> None:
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
        raise NotImplementedError

    @abstractmethod
    def create_service(self, spec: ComposeServiceSpec) -> str:
        raise NotImplementedError

    @abstractmethod
    def service_health(self, container_id: str) -> str | None:
        raise NotImplementedError

    @abstractmethod
    def service_status(
        self,
        container_id: str,
    ) -> ContainerRuntimeStatus | None:
        raise NotImplementedError
