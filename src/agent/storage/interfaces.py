"""Storage 仓储协议和跨模块记录。

这些 Protocol 让 Security/Tool Executor 依赖接口而非 SQLite 实现，
同时允许单元测试使用内存桩。生产实现在 repositories 子包中。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from agent.domain.common import Message
from agent.domain.execution import ExecutionRecord, ExecutionStatus
from agent.security.types import ApprovalRequest, ApprovalStatus


class ExecutionRepository(Protocol):
    """工具执行记录的状态机持久化接口。"""

    def create(self, record: ExecutionRecord) -> ExecutionRecord:
        """创建唯一执行记录并返回补齐时间后的副本。"""
        ...

    def get(self, execution_id: str) -> ExecutionRecord | None:
        """按 ID 查询执行记录。"""
        ...

    def transition(
        self,
        execution_id: str,
        *,
        expected: ExecutionStatus,
        target: ExecutionStatus,
        error: str | None = None,
        result_summary: str | None = None,
        owner_instance_id: str | None = None,
        lease_expires_at: datetime | None = None,
    ) -> ExecutionRecord:
        """在 expected 匹配时原子转换执行状态。"""
        ...

    def find_by_tool_call(
        self,
        conversation_id: str,
        tool_call_id: str,
    ) -> ExecutionRecord | None:
        """按会话和模型工具调用 ID 定位执行记录。"""
        ...

    def attach_backend(
        self,
        execution_id: str,
        *,
        backend_type: str,
        backend_execution_id: str,
        backend_labels: dict[str, str],
    ) -> ExecutionRecord:
        """绑定外部后端资源 ID 和标签。"""
        ...


class MessageRepository(Protocol):
    """会话消息追加、读取和未配对工具调用查询接口。"""

    def append(self, conversation_id: str, message: Message) -> int:
        """追加消息并返回其在会话中的顺序号。"""
        ...

    def list(self, conversation_id: str) -> tuple[Message, ...]:
        """按顺序读取完整会话消息。"""
        ...

    def list_unpaired_tool_calls(
        self,
    ) -> tuple[tuple[str, str], ...]:
        """返回所有缺少 Tool Result 的 (conversation_id, tool_call_id)。"""
        ...


class ConversationRepository(Protocol):
    """会话存在性维护接口。"""

    def ensure(self, conversation_id: str, title: str | None = None) -> None:
        """幂等创建会话记录。"""
        ...

    def exists(self, conversation_id: str) -> bool:
        """判断会话是否存在。"""
        ...


class ApprovalRepository(Protocol):
    """审批请求持久化、状态转换和单次消费接口。"""

    def create(self, request: ApprovalRequest) -> ApprovalRequest:
        """保存一条新的审批请求。"""
        ...

    def get_by_execution(
        self, execution_id: str
    ) -> ApprovalRequest | None:
        """查询绑定指定 execution_id 的审批。"""
        ...

    def update_status(
        self,
        approval_id: str,
        *,
        expected: ApprovalStatus,
        target: ApprovalStatus,
        approved_by: str | None = None,
    ) -> ApprovalRequest:
        """按合法状态机更新审批状态。"""
        ...

    def consume(
        self,
        approval_id: str,
        *,
        execution_id: str,
        approval_fingerprint: str,
    ) -> ApprovalRequest:
        """原子消费一次批准且绑定信息匹配的审批。"""
        ...


@dataclass(frozen=True, slots=True)
class SkillInvocationRecord:
    """一次 Skill 脚本调用的不可变审计记录。"""

    skill_id: str
    skill_version: str
    manifest_hash: str
    call_mode: str
    task_id: str | None
    execution_id: str
    script_path: str
    status: str


class SkillInvocationRepository(Protocol):
    """Skill 调用记录读写接口。"""

    def record(self, invocation: SkillInvocationRecord) -> int:
        """追加 Skill 调用记录并返回序号。"""
        ...

    def list_by_execution(
        self, execution_id: str
    ) -> tuple[SkillInvocationRecord, ...]:
        """返回某次执行关联的 Skill 调用记录。"""
        ...
