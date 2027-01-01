"""Gateway 前端的异步审批适配器。

ToolExecutor 在运行时线程中同步等待审批结果。Gateway 把审批请求作为
`approval.request` 事件发给前端，然后等待前端通过 `approval.resolve`
方法回传决定；超时或输入断开时统一拒绝/过期，保持失败关闭。
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from agent.security.types import ApprovalRequest, ApprovalStatus
from .protocol import serialize_approval_request

ApprovalEventEmitter = Callable[[str, Mapping[str, Any]], None]


@dataclass
class _PendingApproval:
    """一次等待前端回复的审批。"""

    event: threading.Event
    status: ApprovalStatus | None = None


class GatewayApprovalManager:
    """把同步审批接口桥接到 JSON-RPC 前端事件。"""

    def __init__(self, emit_event: ApprovalEventEmitter) -> None:
        """保存事件发送函数并创建待审批表。"""
        self._emit_event = emit_event
        self._pending: dict[str, _PendingApproval] = {}
        self._lock = threading.Lock()

    def request_approval(self, request: ApprovalRequest) -> ApprovalStatus:
        """发送审批事件并阻塞当前运行线程，直到前端回传或超时。"""
        pending = _PendingApproval(event=threading.Event())
        with self._lock:
            self._pending[request.approval_id] = pending
        try:
            self._emit_event(
                "approval.request",
                serialize_approval_request(request),
            )
            timeout = _seconds_until_expiry(request.expires_at)
            if timeout <= 0:
                return ApprovalStatus.EXPIRED
            pending.event.wait(timeout)
            return pending.status or ApprovalStatus.EXPIRED
        finally:
            with self._lock:
                self._pending.pop(request.approval_id, None)

    def resolve(
        self,
        approval_id: str,
        status: ApprovalStatus,
    ) -> bool:
        """由 Gateway 读线程回传前端决定；未知审批返回 False。"""
        if status not in {
            ApprovalStatus.APPROVED,
            ApprovalStatus.REJECTED,
            ApprovalStatus.EXPIRED,
        }:
            raise ValueError("审批决定必须是 approved、rejected 或 expired")
        with self._lock:
            pending = self._pending.get(approval_id)
            if pending is None:
                return False
            pending.status = status
            pending.event.set()
        return True

    def reject_all(self) -> int:
        """在 Gateway 关闭时拒绝所有仍等待的审批，返回处理数量。"""
        with self._lock:
            pending = list(self._pending.values())
        for item in pending:
            item.status = ApprovalStatus.REJECTED
            item.event.set()
        return len(pending)


def _seconds_until_expiry(expires_at: datetime | None) -> float:
    """计算审批剩余秒数；没有过期时间时使用 300 秒默认上限。"""
    if expires_at is None:
        return 300.0
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return max(
        0.0,
        (expires_at - datetime.now(timezone.utc)).total_seconds(),
    )
