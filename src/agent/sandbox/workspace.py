from __future__ import annotations

import os
import shutil
from pathlib import Path

from agent.utils.exceptions import SandboxError


_IGNORED_NAMES = {
    ".git",
    ".ssh",
    ".aws",
    ".gnupg",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
}


class WorkspaceManager:
    def __init__(self, sandboxes_root: Path) -> None:
        self.sandboxes_root = Path(sandboxes_root).resolve()

    def create_isolated_copy(
        self,
        source_root: Path,
        *,
        execution_id: str,
        max_bytes: int,
    ) -> Path:
        source = Path(source_root).resolve()
        if not source.is_dir():
            raise SandboxError(f"工作区不存在: {source}")
        self.sandboxes_root.mkdir(parents=True, exist_ok=True)
        destination = self.sandboxes_root / f"workspace-{execution_id}"
        if destination.exists():
            raise SandboxError(f"沙箱工作区已存在: {destination}")
        try:
            shutil.copytree(
                source,
                destination,
                symlinks=False,
                ignore=_ignore_sensitive_and_symlink,
            )
            size = _directory_size(destination)
            if size > max_bytes:
                raise SandboxError(
                    f"隔离副本超过大小上限: {size} > {max_bytes}"
                )
        except Exception:
            self.cleanup(destination)
            raise
        return destination

    def cleanup(self, path: Path) -> None:
        target = Path(path).resolve()
        if target.parent != self.sandboxes_root:
            raise SandboxError("拒绝清理沙箱根目录之外的路径")
        if target.exists():
            shutil.rmtree(target)

    def cleanup_all(self) -> None:
        if not self.sandboxes_root.exists():
            return
        for child in self.sandboxes_root.iterdir():
            if child.is_dir() and child.name.startswith("workspace-"):
                self.cleanup(child)


def _ignore_sensitive_and_symlink(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        full_path = os.path.join(directory, name)
        if (
            name in _IGNORED_NAMES
            or name == ".env"
            or name.startswith(".env.")
            or os.path.islink(full_path)
            or (
                os.path.exists(full_path)
                and not os.path.isdir(full_path)
                and not os.path.isfile(full_path)
            )
        ):
            ignored.add(name)
    return ignored


def _directory_size(root: Path) -> int:
    total = 0
    for current_root, _, files in os.walk(root, followlinks=False):
        for name in files:
            path = Path(current_root) / name
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
    return total
