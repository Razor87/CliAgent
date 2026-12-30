"""任务级沙箱会话池和容器生命周期管理。

同一任务复用容器以减少启动开销，但每次工具调用仍由 ToolExecutor 单独
授权。管理器负责会话上限、空闲/总寿命过期、并发执行计数和淘汰回调，
不负责判断一次命令是否获准。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import replace

from agent.utils.exceptions import SandboxUnavailableError
from agent.utils.logger import get_logger

from .backends.base import SandboxBackend
from .types import SandboxResult, SandboxSession, SandboxSpec


class SandboxManager:
    """管理 task_key 到 SandboxSession 的映射。"""

    def __init__(
        self,
        backend: SandboxBackend,
        *,
        max_session_seconds: int = 3600,
        idle_timeout_seconds: int = 1800,
        max_active_sessions: int = 4,
    ) -> None:
        """初始化会话表、每任务锁和活跃执行计数。"""
        if max_active_sessions <= 0:
            raise ValueError("max_active_sessions 必须大于 0")
        self.backend = backend
        self.max_session_seconds = max_session_seconds
        self.idle_timeout_seconds = idle_timeout_seconds
        self.max_active_sessions = max_active_sessions
        self._sessions: dict[str, SandboxSession] = {}
        self._session_locks: dict[str, threading.Lock] = {}
        self._active_executions: dict[str, int] = {}
        self._lock = threading.RLock()
        self._eviction_callback: Callable[[str], None] | None = None
        self.logger = get_logger("agent.sandbox_manager")

    def set_eviction_callback(
        self,
        callback: Callable[[str], None] | None,
    ) -> None:
        """注册会话淘汰回调，供 Runner 同步清理事务目录等附属资源。"""
        self._eviction_callback = callback

    def get_session(self, task_key: str) -> SandboxSession | None:
        """获取任务会话；过期会话会被移除并触发回调。"""
        evicted: list[str] = []
        with self._lock:
            session = self._sessions.get(task_key)
            if session is None:
                self.logger.debug(
                    "sandbox_session_miss",
                    task_key=task_key,
                )
                return None
            if self._expired(session):
                self._remove_locked(task_key)
                evicted.append(task_key)
                session = None
                self.logger.debug(
                    "sandbox_session_expired",
                    task_key=task_key,
                )
        self._notify_evicted(evicted)
        return session

    def open_session(
        self,
        task_key: str,
        spec: SandboxSpec,
    ) -> SandboxSession:
        """复用有效会话，或创建并启动新的任务容器。

        超过并发上限时只能淘汰当前未执行的最近最少使用会话；所有会话
        都在执行中则拒绝新会话。创建/启动失败会立即删除半成品容器。
        """
        evicted: list[str] = []
        with self._lock:
            existing = self._sessions.get(task_key)
            if existing is not None:
                if not self._expired(existing):
                    self.logger.debug(
                        "sandbox_session_reuse",
                        task_key=task_key,
                        sandbox_id=existing.container_id,
                    )
                    return existing
                self._remove_locked(task_key)
                evicted.append(task_key)

            self._evict_expired_locked(evicted)
            while len(self._sessions) >= self.max_active_sessions:
                victim = self._least_recent_inactive_locked()
                if victim is None:
                    self._notify_evicted(evicted)
                    raise SandboxUnavailableError(
                        "并发沙箱数量已达上限，且所有会话都在执行中"
                    )
                self._remove_locked(victim)
                evicted.append(victim)
                self.logger.debug(
                    "sandbox_session_evicted",
                    task_key=task_key,
                    victim_task_key=victim,
                    max_active_sessions=self.max_active_sessions,
                )

            container_id = self.backend.create(spec)
            try:
                # 容器创建后先连接所需网络，再启动；中途失败必须清理。
                extra_networks = (
                    spec.additional_networks
                    if spec.constraints.network_enabled
                    else spec.additional_networks[1:]
                )
                for network_name in extra_networks:
                    self.backend.connect_container(
                        container_id,
                        network_name,
                    )
                self.backend.start(container_id)
            except Exception:
                self.backend.remove(container_id)
                raise
            session = SandboxSession(
                task_key=task_key,
                container_id=container_id,
                spec=spec,
            )
            self._sessions[task_key] = session
            self._session_locks.setdefault(task_key, threading.Lock())
            self._active_executions.setdefault(task_key, 0)
        self._notify_evicted(evicted)
        self.logger.info(
            "sandbox_session_opened",
            sandbox_id=container_id,
            task_key=task_key,
            image=spec.image,
            workspace_mode=spec.constraints.workspace_mode.value,
            network_enabled=spec.constraints.network_enabled,
            trace_id=spec.labels.get("agent.trace_id"),
            execution_id=spec.labels.get("agent.execution_id"),
            task_id=spec.labels.get("agent.task_id"),
            conversation_id=spec.labels.get("agent.conversation_id"),
        )
        return session

    def execute(
        self,
        session: SandboxSession,
        *,
        command: tuple[str, ...],
        cwd: str,
        timeout_seconds: float | None = None,
    ) -> SandboxResult:
        """在指定会话中执行一条命令，并把剩余任务时间收紧到命令超时。"""
        with self._lock:
            session_lock = self._session_locks.get(session.task_key)
            if session_lock is None:
                raise SandboxUnavailableError("任务沙箱会话已关闭")
        with session_lock:
            evicted: list[str] = []
            with self._lock:
                current = self._sessions.get(session.task_key)
                if current is None:
                    raise SandboxUnavailableError("任务沙箱会话已关闭")
                if self._expired(current):
                    self._remove_locked(session.task_key)
                    evicted.append(session.task_key)
                    current = None
                else:
                    command_timeout = (
                        current.spec.constraints.resources.timeout_seconds
                        or 300
                    )
                    if timeout_seconds is not None:
                        if timeout_seconds < 1:
                            raise SandboxUnavailableError(
                                "剩余任务时间不足 1 秒，拒绝启动命令"
                            )
                        command_timeout = min(
                            command_timeout,
                            int(timeout_seconds),
                        )
                    self._active_executions[session.task_key] = (
                        self._active_executions.get(session.task_key, 0) + 1
                    )
            self.logger.debug(
                "sandbox_command_started",
                sandbox_id=session.container_id,
                command_arg_count=len(command),
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                output_bytes=(
                    session.spec.constraints.resources.output_bytes
                    or 65536
                ),
                trace_id=session.spec.labels.get("agent.trace_id"),
                execution_id=session.spec.labels.get("agent.execution_id"),
            )
            if evicted:
                self._notify_evicted(evicted)
                raise SandboxUnavailableError("任务沙箱已过期")
            assert current is not None
            try:
                execution = self.backend.exec_command(
                    current.container_id,
                    command=command,
                    cwd=cwd,
                    timeout_seconds=command_timeout,
                    output_bytes=(
                        current.spec.constraints.resources.output_bytes
                        or 65536
                    ),
                )
            finally:
                # 无论命令成功、超时还是异常，都释放“正在执行”计数。
                with self._lock:
                    self._active_executions[session.task_key] = max(
                        0,
                        self._active_executions.get(session.task_key, 1) - 1,
                    )
            with self._lock:
                latest = self._sessions.get(session.task_key)
                if latest is not None:
                    self._sessions[session.task_key] = replace(
                        latest,
                        last_used_at=time.monotonic(),
                    )
        result = SandboxResult(
            sandbox_id=current.container_id,
            exit_code=execution.exit_code,
            stdout=execution.stdout.decode("utf-8", errors="replace"),
            stderr=execution.stderr.decode("utf-8", errors="replace"),
            timed_out=execution.timed_out,
            output_truncated=execution.output_truncated,
            duration_ms=execution.duration_ms,
        )
        self.logger.info(
            "sandbox_command_completed",
            sandbox_id=result.sandbox_id,
            exit_code=result.exit_code,
            timed_out=result.timed_out,
            output_truncated=result.output_truncated,
            duration_ms=result.duration_ms,
            trace_id=current.spec.labels.get("agent.trace_id"),
            execution_id=current.spec.labels.get("agent.execution_id"),
            task_id=current.spec.labels.get("agent.task_id"),
            conversation_id=current.spec.labels.get("agent.conversation_id"),
        )
        return result

    def close_session(self, task_key: str) -> bool:
        """关闭并删除任务会话；不存在时返回 False。"""
        with self._lock:
            removed = self._remove_locked(task_key)
        return removed

    def cleanup_expired(self) -> int:
        """主动清理所有已过期且当前未执行命令的会话。"""
        evicted: list[str] = []
        with self._lock:
            self._evict_expired_locked(evicted)
        self._notify_evicted(evicted)
        return len(evicted)

    def _remove_locked(self, task_key: str) -> bool:
        """在持有全局锁时移除会话并删除容器。"""
        session = self._sessions.pop(task_key, None)
        self._session_locks.pop(task_key, None)
        self._active_executions.pop(task_key, None)
        if session is None:
            return False
        self.backend.remove(session.container_id)
        return True

    def _evict_expired_locked(self, evicted: list[str]) -> None:
        """只淘汰没有活跃 exec 的过期会话，避免中断正在执行的命令。"""
        expired = [
            task_key
            for task_key, session in self._sessions.items()
            if self._active_executions.get(task_key, 0) == 0
            and self._expired(session)
        ]
        for task_key in expired:
            self._remove_locked(task_key)
            evicted.append(task_key)

    def _least_recent_inactive_locked(self) -> str | None:
        """返回最近最少使用且没有活跃执行的会话键。"""
        candidates = [
            (session.last_used_at, task_key)
            for task_key, session in self._sessions.items()
            if self._active_executions.get(task_key, 0) == 0
        ]
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][1]

    def _expired(self, session: SandboxSession) -> bool:
        """检查总寿命或空闲时间任一是否超过限制。"""
        now = time.monotonic()
        return (
            now - session.created_at > self.max_session_seconds
            or now - session.last_used_at > self.idle_timeout_seconds
        )

    def _notify_evicted(self, task_keys: list[str]) -> None:
        """在释放全局锁后通知外部清理回调，避免回调重入死锁。"""
        callback = self._eviction_callback
        if callback is None:
            return
        for task_key in task_keys:
            callback(task_key)
