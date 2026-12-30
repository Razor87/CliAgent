"""镜像可用性检查和受控 Dockerfile 构建。

Dockerfile 和构建脚本属于不可信输入。构建前先静态拒绝 Docker Socket、
外部前端语法和危险构建权限；构建时只使用过滤后的隔离副本作为上下文；
只有受控后端生成的 digest 才会注册到 ImageResolver。
"""

from __future__ import annotations

import shlex
import time
from pathlib import Path

from agent.utils.exceptions import SandboxError, SandboxUnavailableError

from .backends.base import SandboxBackend
from .image_resolver import ImageResolver
from .types import BuiltImage, ProjectBuildSettings
from .workspace import WorkspaceManager


class ImageManager:
    """确保固定镜像已存在，并按配置决定是否允许 pull。"""

    def __init__(
        self,
        *,
        allow_pull: bool = False,
        allowed_registries: frozenset[str] = frozenset({"docker.io"}),
    ) -> None:
        """保存是否允许拉取以及允许的 Registry 集合。"""
        self.allow_pull = allow_pull
        self.allowed_registries = allowed_registries

    def ensure_available(
        self,
        backend: SandboxBackend,
        image: str,
    ) -> None:
        """验证后端和镜像状态；缺失时仅在允许的 Registry 中拉取。"""
        if not backend.available():
            raise SandboxUnavailableError("Docker sandbox backend 不可用")
        if backend.image_exists(image):
            return
        if not self.allow_pull:
            raise SandboxUnavailableError(
                f"沙箱镜像不存在或未预加载: {image}"
            )
        registry = image_registry(image)
        if registry not in self.allowed_registries:
            raise SandboxUnavailableError(
                f"镜像 Registry 不在允许列表: {registry}"
            )
        backend.pull_image(image)
        if not backend.image_exists(image):
            raise SandboxUnavailableError(
                f"镜像拉取后仍不可用: {image}"
            )


def image_registry(image: str) -> str:
    """推断镜像所属 Registry；无显式域名时返回 docker.io。"""
    without_digest = image.split("@", 1)[0]
    first = without_digest.split("/", 1)[0]
    if "/" in without_digest and (
        "." in first or ":" in first or first == "localhost"
    ):
        return first
    return "docker.io"


class ProjectImageBuilder:
    """执行受控项目镜像构建并登记结果。"""

    def __init__(
        self,
        *,
        backend: SandboxBackend,
        workspace_manager: WorkspaceManager,
        image_resolver: ImageResolver,
        settings: ProjectBuildSettings,
    ) -> None:
        """保存后端、工作区管理器、解析器和构建限制。"""
        self.backend = backend
        self.workspace_manager = workspace_manager
        self.image_resolver = image_resolver
        self.settings = settings

    def build(
        self,
        *,
        workspace_root: Path,
        dockerfile: str,
        execution_id: str,
        timeout_seconds: float | None = None,
    ) -> BuiltImage:
        """在隔离上下文中构建项目镜像。

        Dockerfile 路径必须是工作区相对普通文件；超时会同时受项目配置和
        当前任务剩余时间约束。构建失败不会登记镜像，结束后始终删除副本。
        """
        source_root = Path(workspace_root).resolve()
        relative = Path(dockerfile)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not dockerfile
        ):
            raise SandboxError("Dockerfile 必须使用工作区相对路径")
        source_dockerfile = source_root.joinpath(*relative.parts)
        if source_dockerfile.is_symlink() or not source_dockerfile.is_file():
            raise SandboxError(f"Dockerfile 不存在或不是普通文件: {dockerfile}")
        content = source_dockerfile.read_text(encoding="utf-8")
        _preflight_dockerfile(content, backend=self.backend)
        if not self.backend.available():
            raise SandboxUnavailableError("Docker builder 不可用")
        build_timeout = self.settings.timeout_seconds
        build_deadline: float | None = None
        if timeout_seconds is not None:
            if timeout_seconds < 1:
                raise SandboxError("任务剩余时间不足 1 秒，拒绝启动镜像构建")
            build_deadline = time.monotonic() + timeout_seconds
            build_timeout = min(build_timeout, int(timeout_seconds))

        context = self.workspace_manager.create_isolated_copy(
            source_root,
            execution_id=f"build-{execution_id}",
            max_bytes=self.settings.max_context_bytes,
        )
        try:
            # 复制上下文会耗时，因此复制后重新计算任务剩余时间。
            if build_deadline is not None:
                remaining = build_deadline - time.monotonic()
                if remaining < 1:
                    raise SandboxError(
                        "复制构建上下文后任务剩余时间不足 1 秒，拒绝构建"
                    )
                build_timeout = min(
                    self.settings.timeout_seconds,
                    int(remaining),
                )
            context_dockerfile = context.joinpath(*relative.parts)
            if context_dockerfile.is_symlink() or not context_dockerfile.is_file():
                raise SandboxError("过滤后的构建上下文缺少 Dockerfile")
            tag = f"agent-project-{execution_id}"
            result = self.backend.build_image(
                context_dir=str(context),
                dockerfile=str(context_dockerfile),
                tag=tag,
                builder=self.settings.builder,
                timeout_seconds=build_timeout,
                output_bytes=self.settings.output_bytes,
            )
            self.image_resolver.register_built(
                source_root,
                result.image_id,
            )
            return BuiltImage(
                tag=result.tag,
                image_id=result.image_id,
                output=result.stdout + result.stderr,
                duration_ms=result.duration_ms,
            )
        finally:
            self.workspace_manager.cleanup(context)


def _preflight_dockerfile(
    content: str,
    *,
    backend: SandboxBackend,
) -> None:
    """对 Dockerfile 做最小静态安全检查，拒绝常见提权和宿主访问写法。"""
    if not content.strip():
        raise SandboxError("Dockerfile 为空")
    lower = content.lower()
    if "# syntax=" in lower:
        raise SandboxError("禁止通过 # syntax 指令加载外部前端")
    stage_names: set[str] = set()
    for line_number, line in enumerate(content.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        lowered = stripped.lower()
        if "/var/run/docker.sock" in lowered or "docker.sock" in lowered:
            raise SandboxError(
                f"Dockerfile 第 {line_number} 行引用了 Docker Socket"
            )
        if lowered.startswith("run"):
            # 构建器常见的逃逸/宿主网络选项必须在构建前拒绝。
            forbidden = (
                "--security=insecure",
                "--allow=",
                "--network=host",
            )
            if any(token in lowered for token in forbidden):
                raise SandboxError(
                    f"Dockerfile 第 {line_number} 行包含禁止的构建权限"
                )
        if lowered.startswith("from "):
            # 基础镜像必须已存在且固定；不允许动态 ARG 决定 FROM。
            try:
                tokens = shlex.split(stripped)
            except ValueError as exc:
                raise SandboxError(f"Dockerfile 第 {line_number} 行格式非法") from exc
            index = 1
            while index < len(tokens) and tokens[index].startswith("--"):
                index += 1
            if index >= len(tokens):
                raise SandboxError(f"Dockerfile 第 {line_number} 行缺少基础镜像")
            image = tokens[index]
            if image.lower() == "scratch":
                continue
            if image.startswith("$"):
                raise SandboxError("Dockerfile 不允许动态 ARG 基础镜像")
            if image.lower() in stage_names:
                continue
            if not backend.image_exists(image):
                raise SandboxUnavailableError(
                    f"基础镜像必须已存在或固定 digest: {image}"
                )
            stage_alias = (
                tokens[index + 2].lower()
                if len(tokens) >= index + 3
                and tokens[index + 1].lower() == "as"
                else None
            )
            if stage_alias:
                stage_names.add(stage_alias)
