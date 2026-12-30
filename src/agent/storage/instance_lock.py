"""单数据目录的进程级实例锁。

数据库恢复、索引导出和沙箱清理都假定同一 data_dir 只有一个 Agent
实例在运行。本模块同时使用进程内集合与 flock，阻止同进程重复创建和
跨进程并发占用。
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import IO

from agent.utils.exceptions import StorageError


try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX is the supported runtime.
    fcntl = None  # type: ignore[assignment]


class InstanceLock:
    """阻止两个 Agent 实例同时使用同一个数据目录。"""

    _registry_lock = threading.Lock()
    _held_paths: set[str] = set()

    def __init__(self, path: Path) -> None:
        """尝试非阻塞获取排他锁；失败时立即抛出 StorageError。"""
        self.path = Path(path).resolve()
        self._handle: IO[str] | None = None
        self._key = str(self.path)
        with self._registry_lock:
            if self._key in self._held_paths:
                raise StorageError(
                    f"数据目录已被另一个 Agent 实例占用: {self.path.parent}"
                )
            self._held_paths.add(self._key)

        try:
            if fcntl is None:
                raise StorageError("当前平台不支持数据目录实例锁")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.path.open("a+", encoding="utf-8")
            try:
                fcntl.flock(
                    handle.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
            except OSError as exc:
                handle.close()
                raise StorageError(
                    f"数据目录已被另一个 Agent 实例占用: {self.path.parent}"
                ) from exc
            self._handle = handle
        except Exception:
            with self._registry_lock:
                self._held_paths.discard(self._key)
            raise

    def release(self) -> None:
        """释放文件和进程内标记；重复调用是安全的。"""
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
            with self._registry_lock:
                self._held_paths.discard(self._key)

    def __enter__(self) -> InstanceLock:
        """支持 with 生命周期管理。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时释放锁。"""
        self.release()

    def __del__(self) -> None:
        """对象销毁时尽最大努力释放锁。"""
        self.release()
