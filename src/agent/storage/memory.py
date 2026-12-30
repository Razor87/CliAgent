"""仓储协议的线程内存测试实现。

这些实现不提供持久化或跨进程一致性，只用于单元测试验证状态机、
审批消费和仓储契约。高风险执行不能把内存桩当成生产存储。
"""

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
    """内存执行仓储，仅用于契约测试。"""

    def __init__(self) -> None:
        self._records: dict[str, ExecutionRecord] = {}

    def create(self, record: ExecutionRecord) -> ExecutionRecord:
        """创建唯一 execution_id 记录并补齐时间字段。"""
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
        """按执行 ID 查询记录。"""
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
        """以 expected 为乐观锁前提转换状态并更新租约/终态。"""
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
        """返回会话中最近一次对应 model tool call 的执行记录。"""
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
        """把 Docker 等后端的外部资源 ID 和标签绑定到执行记录。"""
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
    """内存审批仓储，用于验证一次性消费和过期语义。"""

    def __init__(self) -> None:
        """初始化空审批表。"""
        self._by_id: dict[str, ApprovalRequest] = {}

    def create(self, request: ApprovalRequest) -> ApprovalRequest:
        """保存唯一 approval_id 的审批请求。"""
        if request.approval_id in self._by_id:
            raise ValueError(f"approval_id 已存在: {request.approval_id}")
        self._by_id[request.approval_id] = request
        return request

    def get_by_execution(
        self, execution_id: str
    ) -> ApprovalRequest | None:
        """返回绑定指定 execution_id 的审批记录。"""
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
        """按白名单状态转换审批，并写入批准者和时间。"""
        try:
            current = self._by_id[approval_id]
        except KeyError as exc:
            raise KeyError(f"未知 approval_id: {approval_id}") from exc
        if current.status is not expected:
            raise ValueError(
                f"审批状态冲突: expected={expected.value}, current={current.status.value}"
            )
        allowed = {
            # APPROVED 只能再转为 EXPIRED 或被 consume 转为 CONSUMED。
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
        """原子消费一次已批准且未过期的审批；绑定信息不一致则拒绝。"""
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
            # CONSUMED 是终态，确保审批不能用于后续重试或其他执行。
            status=ApprovalStatus.CONSUMED,
            consumed_at=now,
        )
        self._by_id[approval_id] = consumed
        return consumed


class InMemorySkillInvocationRepository:
    """内存 Skill 调用记录仓储。"""

    def __init__(self) -> None:
        """初始化空记录列表。"""
        self.records: list[SkillInvocationRecord] = []

    def record(self, invocation: SkillInvocationRecord) -> int:
        """追加调用记录并返回一基序号。"""
        self.records.append(invocation)
        return len(self.records)

    def list_by_execution(
        self, execution_id: str
    ) -> tuple[SkillInvocationRecord, ...]:
        """返回某次执行关联的所有 Skill 调用记录。"""
        return tuple(
            item
            for item in self.records
            if item.execution_id == execution_id
        )

