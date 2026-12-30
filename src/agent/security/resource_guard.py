"""受控本地文件访问边界。

ResourceGuard 使用目录文件描述符、O_NOFOLLOW、路径规范化和硬链接检查，
把工具的相对路径约束在 allowed_roots 内。它既能解析只读目标，也能以
临时文件 + fsync + rename 的方式原子写入，防止符号链接逃逸和半写文件。
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from agent.utils.logger import get_logger

from .types import Resource


class ResourceAccessError(Exception):
    """本地文件操作越过资源安全边界。"""


class ResourceGuard:
    """授权根目录下的路径解析、读取、原子写入和删除守卫。"""

    def __init__(self, allowed_roots: tuple[Path, ...]) -> None:
        """解析并固定所有授权根目录，后续不再接受动态扩展。"""
        self.allowed_roots = tuple(
            Path(root).resolve() for root in allowed_roots
        )
        self.logger = get_logger("agent.security.resource_guard")

    def normalize_relative(
        self,
        raw_path: str,
        *,
        workspace_root: Path,
    ) -> Resource:
        """把工具传入的相对路径解析为已授权的资源对象。

        路径必须存在、不能是绝对路径、不能包含 `..`，并且解析后的真实
        路径仍在工作区根内；普通文件还必须不是硬链接。
        """
        root = Path(workspace_root).resolve()
        if root not in self.allowed_roots:
            raise ResourceAccessError(f"工作区未授权: {workspace_root}")
        if not raw_path or "\x00" in raw_path:
            raise ResourceAccessError("路径无效")

        path = Path(raw_path)
        if path.is_absolute():
            raise ResourceAccessError("本地文件工具只接受工作区相对路径")
        parts = tuple(part for part in path.parts if part not in {"", "."})
        if any(part == ".." for part in parts):
            raise ResourceAccessError("禁止访问父目录")

        candidate = root.joinpath(*parts)
        try:
            resolved = candidate.resolve(strict=True)
        except FileNotFoundError as exc:
            raise ResourceAccessError(f"路径不存在: {raw_path}") from exc
        except OSError as exc:
            raise ResourceAccessError(f"无法解析路径 {raw_path}: {exc}") from exc

        if not resolved.is_relative_to(root):
            raise ResourceAccessError("路径逃逸出授权工作区")
        if resolved.is_file():
            # 硬链接可能把授权目录内的路径指向目录外的同一 inode。
            _reject_hardlink(resolved.stat())
        resource = Resource(
            resource_type="file" if resolved.is_file() else "directory",
            canonical_path=str(resolved),
            workspace_root=str(root),
            relative_parts=parts,
        )
        self.logger.debug(
            "resource_normalized",
            relative_path="/".join(parts),
            resource_type=resource.resource_type,
            has_root=bool(resource.workspace_root),
        )
        return resource

    def is_allowed(self, resource: Resource) -> bool:
        """再次校验资源的工作区归属，供执行前最后一道检查使用。"""
        root = Path(resource.workspace_root).resolve()
        if root not in self.allowed_roots:
            return False
        try:
            resolved = Path(resource.canonical_path).resolve(strict=False)
        except OSError:
            return False
        allowed = resolved.is_relative_to(root)
        self.logger.debug(
            "resource_access_checked",
            relative_path="/".join(resource.relative_parts),
            allowed=allowed,
        )
        return allowed

    def sha256_regular_file(self, resource: Resource) -> str:
        """通过受控文件描述符分块计算普通文件 SHA-256。"""
        digest = hashlib.sha256()
        with self.open_regular_file(resource) as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        value = digest.hexdigest()
        self.logger.debug(
            "resource_hash_computed",
            relative_path="/".join(resource.relative_parts),
            sha256=value,
        )
        return value

    def normalize_write_target(
        self,
        raw_path: str,
        *,
        workspace_root: Path,
    ) -> Resource:
        """规范化一个可能尚不存在的写入目标。

        父目录必须存在且不能通过符号链接逃逸；目标若存在只能是普通文件，
        不能被目录、符号链接或硬链接覆盖。
        """
        root = Path(workspace_root).resolve()
        if root not in self.allowed_roots:
            raise ResourceAccessError(f"工作区未授权: {workspace_root}")
        parts = self._relative_parts(raw_path)
        if not parts:
            raise ResourceAccessError("写入目标不能是工作区根目录")
        candidate = root.joinpath(*parts)
        try:
            parent = candidate.parent.resolve(strict=True)
        except FileNotFoundError as exc:
            raise ResourceAccessError(f"父目录不存在: {raw_path}") from exc
        if not parent.is_relative_to(root):
            raise ResourceAccessError("写入目标逃逸出授权工作区")
        target = parent / parts[-1]
        if target.exists() or target.is_symlink():
            try:
                info = target.lstat()
            except OSError as exc:
                raise ResourceAccessError(f"无法检查写入目标: {exc}") from exc
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ResourceAccessError("只允许覆盖普通文件")
            _reject_hardlink(info)
        resource = Resource(
            resource_type="file",
            canonical_path=str(target),
            workspace_root=str(root),
            relative_parts=parts,
        )
        self.logger.debug(
            "resource_write_target_normalized",
            relative_path="/".join(parts),
            existing=target.exists(),
        )
        return resource

    def create_parent_directories(
        self,
        raw_path: str,
        *,
        workspace_root: Path,
    ) -> None:
        """以 dir_fd 相对操作创建缺失父目录，逐级使用 O_NOFOLLOW。"""
        root = Path(workspace_root).resolve()
        if root not in self.allowed_roots:
            raise ResourceAccessError(f"工作区未授权: {workspace_root}")
        parts = self._relative_parts(raw_path)
        if len(parts) <= 1:
            return
        root_fd = os.open(
            str(root),
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
        )
        current_fd = root_fd
        self.logger.debug(
            "resource_parent_directories_started",
            relative_path="/".join(parts),
        )
        try:
            for part in parts[:-1]:
                try:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY
                        | getattr(os, "O_DIRECTORY", 0)
                        | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=current_fd,
                    )
                except FileNotFoundError:
                    os.mkdir(part, 0o755, dir_fd=current_fd)
                    next_fd = os.open(
                        part,
                        os.O_RDONLY
                        | getattr(os, "O_DIRECTORY", 0)
                        | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=current_fd,
                    )
                if current_fd != root_fd:
                    os.close(current_fd)
                current_fd = next_fd
        finally:
            if current_fd != root_fd:
                os.close(current_fd)
            os.close(root_fd)
        self.logger.debug(
            "resource_parent_directories_finished",
            relative_path="/".join(parts),
        )

    def write_bytes(self, resource: Resource, data: bytes) -> None:
        """原子写入普通文件。

        先写入随机临时文件并 fsync，再通过 os.replace 原子替换目标；
        失败时清理临时文件，避免留下半写内容。
        """
        if not self.is_allowed(resource) or not resource.relative_parts:
            raise ResourceAccessError("写入目标不在授权范围内")
        root_fd = self._open_root(resource)
        self.logger.debug(
            "resource_write_started",
            relative_path="/".join(resource.relative_parts),
            content_bytes=len(data),
        )
        parent_fd = root_fd
        temp_name: str | None = None
        try:
            parent_fd = self._walk_directories(
                root_fd, resource.relative_parts[:-1]
            )
            final_name = resource.relative_parts[-1]
            try:
                existing = os.stat(
                    final_name,
                    dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                existing = None
            if existing is not None and not stat.S_ISREG(existing.st_mode):
                raise ResourceAccessError("只允许覆盖普通文件")
            if existing is not None:
                _reject_hardlink(existing)

            temp_name = f".agent-tmp-{uuid4().hex}"
            temp_fd = os.open(
                temp_name,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=parent_fd,
            )
            try:
                view = memoryview(data)
                while view:
                    written = os.write(temp_fd, view)
                    view = view[written:]
                os.fsync(temp_fd)
            finally:
                os.close(temp_fd)
            os.replace(
                temp_name,
                final_name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            temp_name = None
            os.fsync(parent_fd)
        except Exception:
            if temp_name is not None:
                try:
                    os.unlink(temp_name, dir_fd=parent_fd)
                except OSError:
                    pass
            raise
        finally:
            if parent_fd != root_fd:
                os.close(parent_fd)
            os.close(root_fd)
        self.logger.debug(
            "resource_write_finished",
            relative_path="/".join(resource.relative_parts),
            content_bytes=len(data),
        )

    def delete_file(self, resource: Resource) -> None:
        """只删除普通文件，拒绝目录、符号链接和硬链接。"""
        if not self.is_allowed(resource) or not resource.relative_parts:
            raise ResourceAccessError("删除目标不在授权范围内")
        root_fd = self._open_root(resource)
        self.logger.debug(
            "resource_delete_started",
            relative_path="/".join(resource.relative_parts),
        )
        parent_fd = root_fd
        try:
            parent_fd = self._walk_directories(
                root_fd, resource.relative_parts[:-1]
            )
            final_name = resource.relative_parts[-1]
            info = os.stat(
                final_name,
                dir_fd=parent_fd,
                follow_symlinks=False,
            )
            if not stat.S_ISREG(info.st_mode):
                raise ResourceAccessError("只允许删除普通文件")
            _reject_hardlink(info)
            os.unlink(final_name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except FileNotFoundError as exc:
            raise ResourceAccessError("删除目标不存在") from exc
        finally:
            if parent_fd != root_fd:
                os.close(parent_fd)
            os.close(root_fd)
        self.logger.debug(
            "resource_delete_finished",
            relative_path="/".join(resource.relative_parts),
        )

    def open_regular_file(self, resource: Resource) -> BinaryIO:
        """打开只读普通文件，并返回已绑定 fd 的二进制流。"""
        if not self.is_allowed(resource):
            raise ResourceAccessError("资源不在授权范围内")
        if not resource.relative_parts:
            raise ResourceAccessError("工作区根目录不能作为文件读取")
        root_fd = self._open_root(resource)
        self.logger.debug(
            "resource_file_open_started",
            relative_path="/".join(resource.relative_parts),
        )
        try:
            parent_fd = self._walk_directories(root_fd, resource.relative_parts[:-1])
            file_fd = os.open(
                resource.relative_parts[-1],
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=parent_fd,
            )
            try:
                info = os.fstat(file_fd)
                if not stat.S_ISREG(info.st_mode):
                    raise ResourceAccessError("只能读取普通文件")
                _reject_hardlink(info)
                self.logger.debug(
                    "resource_file_opened",
                    relative_path="/".join(resource.relative_parts),
                    size_bytes=info.st_size,
                )
                return os.fdopen(file_fd, "rb", closefd=True)
            except Exception:
                os.close(file_fd)
                raise
        finally:
            if "parent_fd" in locals() and parent_fd != root_fd:
                os.close(parent_fd)
            os.close(root_fd)

    def list_directory(self, resource: Resource) -> list[dict[str, str]]:
        """列出目录项并标记类型，不跟随符号链接读取目标。"""
        if not self.is_allowed(resource):
            raise ResourceAccessError("资源不在授权范围内")
        root_fd = self._open_root(resource)
        try:
            dir_fd = self._walk_directories(root_fd, resource.relative_parts)
            try:
                entries: list[dict[str, str]] = []
                for name in sorted(os.listdir(dir_fd)):
                    info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        kind = "directory"
                    elif stat.S_ISREG(info.st_mode):
                        kind = "file"
                    elif stat.S_ISLNK(info.st_mode):
                        kind = "symlink"
                    else:
                        kind = "other"
                    entries.append({"name": name, "type": kind})
                self.logger.debug(
                    "resource_directory_listed",
                    relative_path="/".join(resource.relative_parts),
                    entry_count=len(entries),
                )
                return entries
            finally:
                if dir_fd != root_fd:
                    os.close(dir_fd)
        finally:
            os.close(root_fd)

    def _open_root(self, resource: Resource) -> int:
        """打开工作区根目录，作为所有相对路径操作的 dir_fd 起点。"""
        return os.open(
            resource.workspace_root,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
        )

    @staticmethod
    def _relative_parts(raw_path: str) -> tuple[str, ...]:
        """校验相对路径语法并过滤空组件和当前目录组件。"""
        if not raw_path or "\x00" in raw_path:
            raise ResourceAccessError("路径无效")
        path = Path(raw_path)
        if path.is_absolute():
            raise ResourceAccessError("本地文件工具只接受工作区相对路径")
        parts = tuple(part for part in path.parts if part not in {"", "."})
        if any(part == ".." for part in parts):
            raise ResourceAccessError("禁止访问父目录")
        return parts

    def _walk_directories(self, root_fd: int, parts: tuple[str, ...]) -> int:
        """逐级打开目录并拒绝符号链接，返回最末级目录 fd。"""
        current_fd = root_fd
        try:
            for part in parts:
                next_fd = os.open(
                    part,
                    os.O_RDONLY
                    | getattr(os, "O_DIRECTORY", 0)
                    | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=current_fd,
                )
                if current_fd != root_fd:
                    os.close(current_fd)
                current_fd = next_fd
            return current_fd
        except Exception:
            if current_fd != root_fd:
                os.close(current_fd)
            raise


def _reject_hardlink(info: os.stat_result) -> None:
    """拒绝链接计数大于 1 的文件，降低通过硬链接逃逸授权区的风险。"""
    if info.st_nlink > 1:
        raise ResourceAccessError("拒绝访问存在多个硬链接的普通文件")
