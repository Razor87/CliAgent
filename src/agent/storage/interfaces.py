from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from agent.domain.common import Message
from agent.domain.execution import ExecutionRecord, ExecutionStatus
from agent.security.types import ApprovalRequest, ApprovalStatus


class ExecutionRepository(Protocol):
    def create(self, record: ExecutionRecord) -> ExecutionRecord: ...

    def get(self, execution_id: str) -> ExecutionRecord | None: ...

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
    ) -> ExecutionRecord: ...

    def find_by_tool_call(
        self,
        conversation_id: str,
        tool_call_id: str,
    ) -> ExecutionRecord | None: ...

    def attach_backend(
        self,
        execution_id: str,
        *,
        backend_type: str,
        backend_execution_id: str,
        backend_labels: dict[str, str],
    ) -> ExecutionRecord: ...


class MessageRepository(Protocol):
    def append(self, conversation_id: str, message: Message) -> int: ...

    def list(self, conversation_id: str) -> tuple[Message, ...]: ...

    def list_unpaired_tool_calls(
        self,
    ) -> tuple[tuple[str, str], ...]: ...


class ConversationRepository(Protocol):
    def ensure(self, conversation_id: str, title: str | None = None) -> None: ...

    def exists(self, conversation_id: str) -> bool: ...


class ApprovalRepository(Protocol):
    def create(self, request: ApprovalRequest) -> ApprovalRequest: ...

    def get_by_execution(
        self, execution_id: str
    ) -> ApprovalRequest | None: ...

    def update_status(
        self,
        approval_id: str,
        *,
        expected: ApprovalStatus,
        target: ApprovalStatus,
        approved_by: str | None = None,
    ) -> ApprovalRequest: ...

    def consume(
        self,
        approval_id: str,
        *,
        execution_id: str,
        approval_fingerprint: str,
    ) -> ApprovalRequest: ...


@dataclass(frozen=True, slots=True)
class SkillInvocationRecord:
    skill_id: str
    skill_version: str
    manifest_hash: str
    call_mode: str
    task_id: str | None
    execution_id: str
    script_path: str
    status: str


class SkillInvocationRepository(Protocol):
    def record(self, invocation: SkillInvocationRecord) -> int: ...

    def list_by_execution(
        self, execution_id: str
    ) -> tuple[SkillInvocationRecord, ...]: ...
