"""安全审计事件的最小写入接口及测试实现。

生产环境使用 SQLiteAuditRepository；NullAuditSink 只用于不需要审计的
局部单元测试。高风险操作是否允许在审计失败时继续，由 ToolExecutor
根据风险等级执行 fail-closed 策略，而不是由 sink 自己决定。
"""

from __future__ import annotations

from typing import Protocol

from .types import AuditEvent


class AuditSink(Protocol):
    """同步记录一条审计事件；写入失败应向调用方抛出异常。"""

    def record(self, event: AuditEvent) -> None:
        """持久化一条审计事件。"""
        ...


class NullAuditSink:
    """丢弃所有事件的测试桩。"""

    def record(self, event: AuditEvent) -> None:
        """忽略事件，不改变存储状态。"""
        return None


class InMemoryAuditSink:
    """在内存中保存事件，供测试断言审计顺序和内容。"""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def record(self, event: AuditEvent) -> None:
        """把事件追加到内存列表，供测试断言。"""
        self.events.append(event)
