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
    """Prevent two processes from recovering the same data directory."""

    _registry_lock = threading.Lock()
    _held_paths: set[str] = set()

    def __init__(self, path: Path) -> None:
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
        return self

    def __exit__(self, *_: object) -> None:
        self.release()

    def __del__(self) -> None:
        self.release()
