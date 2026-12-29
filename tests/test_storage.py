from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agent.domain.common import (
    Message,
    MessageContextPolicy,
    Role,
    ToolCall,
)
from agent.domain.execution import ExecutionRecord, ExecutionStatus
from agent.security.types import (
    ApprovalRequest,
    ApprovalStatus,
    AuditEvent,
)
from agent.storage.database import Database
from agent.storage.interfaces import SkillInvocationRecord
from agent.storage.memory import InMemoryExecutionRepository
from agent.storage.recovery import ExecutionRecoveryService
from agent.storage.repositories import (
    SQLiteApprovalRepository,
    SQLiteAuditRepository,
    SQLiteExecutionRepository,
    SQLiteMessageRepository,
    SQLiteSkillInvocationRepository,
)


def test_execution_state_transitions_are_forward_only() -> None:
    repo = InMemoryExecutionRepository()
    repo.create(
        ExecutionRecord(
            execution_id="exec-1",
            tool_name="read_file",
            status=ExecutionStatus.PENDING,
        )
    )
    repo.transition(
        "exec-1",
        expected=ExecutionStatus.PENDING,
        target=ExecutionStatus.AUTHORIZED,
    )
    repo.transition(
        "exec-1",
        expected=ExecutionStatus.AUTHORIZED,
        target=ExecutionStatus.EXECUTING,
    )
    record = repo.transition(
        "exec-1",
        expected=ExecutionStatus.EXECUTING,
        target=ExecutionStatus.SUCCEEDED,
    )

    assert record.status is ExecutionStatus.SUCCEEDED
    with pytest.raises(ValueError, match="非法状态转换"):
        repo.transition(
            "exec-1",
            expected=ExecutionStatus.SUCCEEDED,
            target=ExecutionStatus.EXECUTING,
        )


def test_sqlite_repositories_round_trip(tmp_path) -> None:
    database = Database(tmp_path / "agent.db")
    database.initialize()
    database.initialize()
    assert database.schema_version() == "006_execution_result_summary"

    messages = SQLiteMessageRepository(database)
    call = ToolCall(id="call-1", name="read_file", arguments={"path": "x"})
    messages.append(
        "conv-1",
        Message(
            role=Role.ASSISTANT,
            content=None,
            reasoning_content="thinking",
            tool_calls=(call,),
            context_policy=MessageContextPolicy.CONTINUATION_ONLY,
            truncated=True,
            turn_finish_reason="length",
        ),
    )
    messages.append(
        "conv-1",
        Message(role=Role.TOOL, content="result", tool_call_id="call-1"),
    )
    loaded = messages.list("conv-1")
    assert loaded[0].reasoning_content == "thinking"
    assert loaded[0].tool_calls[0].arguments == {"path": "x"}
    assert loaded[0].context_policy is MessageContextPolicy.CONTINUATION_ONLY
    assert loaded[0].truncated
    assert loaded[0].turn_finish_reason == "length"
    assert loaded[1].tool_call_id == "call-1"
    assert messages.list_unpaired_tool_calls() == ()

    executions = SQLiteExecutionRepository(database)
    executions.create(
        ExecutionRecord(
            execution_id="exec-1",
            tool_name="read_file",
            status=ExecutionStatus.PENDING,
            conversation_id="conv-1",
        )
    )
    executions.transition(
        "exec-1",
        expected=ExecutionStatus.PENDING,
        target=ExecutionStatus.AUTHORIZED,
    )
    assert executions.get("exec-1").status is ExecutionStatus.AUTHORIZED
    with pytest.raises(ValueError, match="状态冲突"):
        executions.transition(
            "exec-1",
            expected=ExecutionStatus.PENDING,
            target=ExecutionStatus.DENIED,
        )

    audit = SQLiteAuditRepository(database)
    audit.record(
        AuditEvent(
            event_type="execution_authorized",
            execution_id="exec-1",
            tool_name="read_file",
            policy_version="policy-v1",
            trace_id="trace-1",
            span_id="span-1",
            decision="allow",
        )
    )
    events = audit.list_by_execution("exec-1")
    assert len(events) == 1
    assert events[0].decision == "allow"
    assert events[0].policy_version == "policy-v1"
    assert events[0].trace_id == "trace-1"
    assert events[0].span_id == "span-1"

    approvals = SQLiteApprovalRepository(database)
    approval_expiry = datetime.now(timezone.utc) + timedelta(minutes=5)
    approvals.create(
        ApprovalRequest(
            approval_id="approval-1",
            execution_id="exec-1",
            approval_fingerprint="fingerprint",
            status=ApprovalStatus.PENDING,
            expires_at=approval_expiry,
        )
    )
    approvals.update_status(
        "approval-1",
        expected=ApprovalStatus.PENDING,
        target=ApprovalStatus.APPROVED,
        approved_by="user",
    )
    consumed = approvals.consume(
        "approval-1",
        execution_id="exec-1",
        approval_fingerprint="fingerprint",
    )
    assert consumed.status is ApprovalStatus.CONSUMED
    assert consumed.expires_at == approval_expiry
    assert consumed.approved_at is not None
    assert consumed.consumed_at is not None
    with pytest.raises(ValueError, match="不可消费"):
        approvals.consume(
            "approval-1",
            execution_id="exec-1",
            approval_fingerprint="fingerprint",
        )
    executions.create(
        ExecutionRecord(
            execution_id="exec-expired",
            tool_name="run_command",
            status=ExecutionStatus.PENDING,
        )
    )
    approvals.create(
        ApprovalRequest(
            approval_id="approval-expired",
            execution_id="exec-expired",
            approval_fingerprint="expired-fingerprint",
            status=ApprovalStatus.APPROVED,
            expires_at=datetime.now(timezone.utc)
            - timedelta(seconds=1),
        )
    )
    with pytest.raises(ValueError, match="审批已过期"):
        approvals.consume(
            "approval-expired",
            execution_id="exec-expired",
            approval_fingerprint="expired-fingerprint",
        )
    expired = approvals.get_by_execution("exec-expired")
    assert expired is not None
    assert expired.status is ApprovalStatus.EXPIRED

    skill_invocations = SQLiteSkillInvocationRepository(database)
    skill_invocations.record(
        SkillInvocationRecord(
            skill_id="code_review",
            skill_version="1.0.0",
            manifest_hash="hash",
            call_mode="both",
            task_id="task-1",
            execution_id="exec-1",
            script_path="scripts/check.py",
            status="succeeded",
        )
    )
    skill_records = skill_invocations.list_by_execution("exec-1")
    assert len(skill_records) == 1
    assert skill_records[0].script_path == "scripts/check.py"


def test_execution_lease_is_persisted_and_cleared_on_completion(
    tmp_path,
) -> None:
    database = Database(tmp_path / "agent.db")
    database.initialize()
    repository = SQLiteExecutionRepository(database)
    repository.create(
        ExecutionRecord(
            execution_id="exec-lease",
            tool_name="run_command",
            status=ExecutionStatus.PENDING,
            conversation_id="conv-1",
            logical_call_id="logical-lease",
            model_tool_call_id="call-lease",
            owner_instance_id="instance-a",
        )
    )
    repository.transition(
        "exec-lease",
        expected=ExecutionStatus.PENDING,
        target=ExecutionStatus.AUTHORIZED,
    )
    lease = datetime.now(timezone.utc) + timedelta(seconds=60)
    executing = repository.transition(
        "exec-lease",
        expected=ExecutionStatus.AUTHORIZED,
        target=ExecutionStatus.EXECUTING,
        owner_instance_id="instance-a",
        lease_expires_at=lease,
    )

    assert executing.owner_instance_id == "instance-a"
    assert executing.lease_expires_at == lease
    assert executing.started_at is not None
    assert executing.finished_at is None
    found = repository.find_by_tool_call("conv-1", "call-lease")
    assert found is not None
    assert found.execution_id == "exec-lease"

    completed = repository.transition(
        "exec-lease",
        expected=ExecutionStatus.EXECUTING,
        target=ExecutionStatus.SUCCEEDED,
        result_summary="sanitized result",
    )
    assert completed.lease_expires_at is None
    assert completed.finished_at is not None
    assert completed.result_summary == "sanitized result"
    stored = repository.get("exec-lease")
    assert stored is not None
    assert stored.result_summary == "sanitized result"


def test_startup_recovery_marks_unknown_and_repairs_tool_pairing(
    tmp_path,
) -> None:
    database = Database(tmp_path / "agent.db")
    database.initialize()
    messages = SQLiteMessageRepository(database)
    executions = SQLiteExecutionRepository(database)
    audit = SQLiteAuditRepository(database)
    call = ToolCall(
        id="call-crash",
        name="run_command",
        arguments={"command": ["true"]},
    )
    messages.append(
        "conv-recover",
        Message(role=Role.ASSISTANT, tool_calls=(call,)),
    )
    executions.create(
        ExecutionRecord(
            execution_id="exec-crash",
            tool_name="run_command",
            status=ExecutionStatus.PENDING,
            conversation_id="conv-recover",
            logical_call_id="logical-crash",
            model_tool_call_id="call-crash",
            owner_instance_id="old-instance",
        )
    )
    executions.transition(
        "exec-crash",
        expected=ExecutionStatus.PENDING,
        target=ExecutionStatus.AUTHORIZED,
    )
    executions.transition(
        "exec-crash",
        expected=ExecutionStatus.AUTHORIZED,
        target=ExecutionStatus.EXECUTING,
        owner_instance_id="old-instance",
        lease_expires_at=datetime.now(timezone.utc)
        + timedelta(seconds=60),
    )
    assert messages.list_unpaired_tool_calls() == (
        ("conv-recover", "call-crash"),
    )

    service = ExecutionRecoveryService(
        execution_repository=executions,
        message_repository=messages,
        audit_sink=audit,
        policy_version="policy-v1",
    )
    report = service.recover()

    assert report.executions_marked_unknown == ("exec-crash",)
    assert report.tool_results_synthesized == (
        ("conv-recover", "call-crash"),
    )
    recovered = executions.get("exec-crash")
    assert recovered.status is ExecutionStatus.UNKNOWN
    assert recovered.lease_expires_at is None
    assert recovered.finished_at is not None
    repaired_messages = messages.list("conv-recover")
    assert repaired_messages[-1].role is Role.TOOL
    assert repaired_messages[-1].tool_call_id == "call-crash"
    assert "tool_outcome_unknown" in (repaired_messages[-1].content or "")
    assert messages.list_unpaired_tool_calls() == ()
    event_types = [event.event_type for event in audit.list_by_execution("exec-crash")]
    assert "execution_recovery_unknown" in event_types
    assert "tool_result_recovered" in event_types

    repeated = service.recover()
    assert repeated.executions_marked_unknown == ()
    assert repeated.tool_results_synthesized == ()
    assert len(messages.list("conv-recover")) == 2
