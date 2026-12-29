from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from agent.domain.execution import (
    ExecutionRecord,
    ExecutionStatus,
    INACTIVE_EXECUTION_STATUSES,
    validate_transition,
)
from agent.security.types import ApprovalRequest, ApprovalStatus
from agent.storage.interfaces import SkillInvocationRecord


class InMemoryExecutionRepository:
    """Contract-test stub. Not suitable for durable or high-risk execution."""

    def __init__(self) -> None:
        self._records: dict[str, ExecutionRecord] = {}

    def create(self, record: ExecutionRecord) -> ExecutionRecord:
        if record.execution_id in self._records:
            raise ValueError(f"execution_id 已存在: {record.execution_id}")
        now = datetime.now(timezone.utc)
        stored = replace(
            record,
            created_at=record.created_at or now,
            updated_at=record.updated_at or now,
        )
        self._records[stored.execution_id] = stored
        return stored

    def get(self, execution_id: str) -> ExecutionRecord | None:
        return self._records.get(execution_id)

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
        try:
            current = self._records[execution_id]
        except KeyError as exc:
            raise KeyError(f"未知 execution_id: {execution_id}") from exc
        if current.status is not expected:
            raise ValueError(
                f"状态冲突: expected={expected.value}, current={current.status.value}"
            )
        validate_transition(current.status, target)
        now = datetime.now(timezone.utc)
        owner = owner_instance_id or current.owner_instance_id
        summary = (
            result_summary
            if result_summary is not None
            else current.result_summary
        )
        lease = current.lease_expires_at
        started = current.started_at
        finished = current.finished_at
        if target is ExecutionStatus.EXECUTING:
            started = started or now
            lease = lease_expires_at
        elif target in INACTIVE_EXECUTION_STATUSES:
            lease = None
            finished = finished or now
        updated = replace(
            current,
            status=target,
            error=error,
            result_summary=summary,
            owner_instance_id=owner,
            lease_expires_at=lease,
            started_at=started,
            finished_at=finished,
            updated_at=now,
        )
        self._records[execution_id] = updated
        return updated

    def find_by_tool_call(
        self,
        conversation_id: str,
        tool_call_id: str,
    ) -> ExecutionRecord | None:
        matches = [
            record
            for record in self._records.values()
            if record.conversation_id == conversation_id
            and record.model_tool_call_id == tool_call_id
        ]
        if not matches:
            return None
        return max(
            matches,
            key=lambda record: record.created_at or datetime.min.replace(
                tzinfo=timezone.utc
            ),
        )

    def attach_backend(
        self,
        execution_id: str,
        *,
        backend_type: str,
        backend_execution_id: str,
        backend_labels: dict[str, str],
    ) -> ExecutionRecord:
        try:
            current = self._records[execution_id]
        except KeyError as exc:
            raise KeyError(f"未知 execution_id: {execution_id}") from exc
        updated = replace(
            current,
            backend_type=backend_type,
            backend_execution_id=backend_execution_id,
            backend_labels=dict(backend_labels),
            updated_at=datetime.now(timezone.utc),
        )
        self._records[execution_id] = updated
        return updated


class InMemoryApprovalRepository:
    def __init__(self) -> None:
        self._by_id: dict[str, ApprovalRequest] = {}

    def create(self, request: ApprovalRequest) -> ApprovalRequest:
        if request.approval_id in self._by_id:
            raise ValueError(f"approval_id 已存在: {request.approval_id}")
        self._by_id[request.approval_id] = request
        return request

    def get_by_execution(
        self, execution_id: str
    ) -> ApprovalRequest | None:
        return next(
            (
                request
                for request in self._by_id.values()
                if request.execution_id == execution_id
            ),
            None,
        )

    def update_status(
        self,
        approval_id: str,
        *,
        expected: ApprovalStatus,
        target: ApprovalStatus,
        approved_by: str | None = None,
    ) -> ApprovalRequest:
        try:
            current = self._by_id[approval_id]
        except KeyError as exc:
            raise KeyError(f"未知 approval_id: {approval_id}") from exc
        if current.status is not expected:
            raise ValueError(
                f"审批状态冲突: expected={expected.value}, current={current.status.value}"
            )
        allowed = {
            ApprovalStatus.PENDING: {
                ApprovalStatus.APPROVED,
                ApprovalStatus.REJECTED,
                ApprovalStatus.EXPIRED,
            },
            ApprovalStatus.APPROVED: {ApprovalStatus.EXPIRED},
        }
        if target not in allowed.get(current.status, set()):
            raise ValueError(
                f"非法审批状态转换: {current.status.value} -> {target.value}"
            )
        updates: dict[str, object] = {"status": target}
        if target is ApprovalStatus.APPROVED:
            updates["approved_by"] = approved_by
            updates["approved_at"] = datetime.now(timezone.utc)
        updated = replace(current, **updates)
        self._by_id[approval_id] = updated
        return updated

    def consume(
        self,
        approval_id: str,
        *,
        execution_id: str,
        approval_fingerprint: str,
    ) -> ApprovalRequest:
        try:
            current = self._by_id[approval_id]
        except KeyError as exc:
            raise KeyError(f"未知 approval_id: {approval_id}") from exc
        if (
            current.status is not ApprovalStatus.APPROVED
            or current.execution_id != execution_id
            or current.approval_fingerprint != approval_fingerprint
        ):
            raise ValueError("审批不可消费或绑定信息不匹配")
        now = datetime.now(timezone.utc)
        if current.expires_at is not None and current.expires_at <= now:
            self._by_id[approval_id] = replace(
                current,
                status=ApprovalStatus.EXPIRED,
            )
            raise ValueError("审批已过期")
        consumed = replace(
            current,
            status=ApprovalStatus.CONSUMED,
            consumed_at=now,
        )
        self._by_id[approval_id] = consumed
        return consumed


class InMemorySkillInvocationRepository:
    def __init__(self) -> None:
        self.records: list[SkillInvocationRecord] = []

    def record(self, invocation: SkillInvocationRecord) -> int:
        self.records.append(invocation)
        return len(self.records)

    def list_by_execution(
        self, execution_id: str
    ) -> tuple[SkillInvocationRecord, ...]:
        return tuple(
            item
            for item in self.records
            if item.execution_id == execution_id
        )

