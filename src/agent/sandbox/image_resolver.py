from __future__ import annotations

from pathlib import Path

from agent.utils.exceptions import SandboxUnavailableError
from agent.utils.logger import get_logger

from .types import SandboxRuntimeSettings


_PROJECT_DETECTORS = (
    ("python", ("pyproject.toml", "requirements.txt")),
    ("node", ("package.json",)),
    ("go", ("go.mod",)),
    ("java", ("pom.xml", "build.gradle", "build.gradle.kts")),
    ("rust", ("Cargo.toml",)),
)


class ImageResolver:
    def __init__(self) -> None:
        self._built_images: dict[Path, str] = {}
        self.logger = get_logger("agent.sandbox.image_resolver")

    def register_built(self, workspace_root: Path, image_id: str) -> None:
        if not _is_pinned(image_id):
            raise SandboxUnavailableError("构建结果必须记录固定 digest")
        self._built_images[Path(workspace_root).resolve()] = image_id
        self.logger.debug(
            "built_image_registered",
            workspace_name=Path(workspace_root).name,
            image=image_id,
        )

    def resolve(
        self,
        settings: SandboxRuntimeSettings,
        workspace_root: Path | None = None,
    ) -> str:
        image = settings.image
        source = "configured" if image is not None else None
        project_type: str | None = None
        if image is None and workspace_root is not None:
            image = self._built_images.get(Path(workspace_root).resolve())
            if image is not None:
                source = "built"
        if image is None and workspace_root is not None:
            project_type = detect_project_type(workspace_root)
            if project_type is not None:
                image = settings.image_profiles.get(project_type)
                if image is not None:
                    source = "profile"
            if image is None and _has_project_build_files(workspace_root):
                raise SandboxUnavailableError(
                    "项目包含 Dockerfile/Compose，但项目镜像尚未构建或受控构建未启用"
                )
        if not image:
            raise SandboxUnavailableError("没有匹配的固定 digest 沙箱镜像")
        if not _is_pinned(image):
            raise SandboxUnavailableError("沙箱镜像必须固定到 digest")
        self.logger.debug(
            "sandbox_image_resolved",
            image=image,
            source=source,
            project_type=project_type,
        )
        return image


def detect_project_type(workspace_root: Path) -> str | None:
    workspace = Path(workspace_root)
    for project_type, markers in _PROJECT_DETECTORS:
        if any((workspace / marker).is_file() for marker in markers):
            return project_type
    return None


def _has_project_build_files(workspace_root: Path) -> bool:
    workspace = Path(workspace_root)
    return any(
        (workspace / name).is_file()
        for name in (
            "Dockerfile",
            "compose.yaml",
            "compose.yml",
            "docker-compose.yml",
            "docker-compose.yaml",
        )
    )


def _is_pinned(image: str) -> bool:
    return image.startswith("sha256:") or "@sha256:" in image
