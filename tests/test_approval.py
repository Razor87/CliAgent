from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent.domain.common import ToolCall
from agent.domain.execution import (
    ExecutionStatus,
    ResourceLimits,
    SandboxCommand,
    WorkspaceMode,
)
from agent.sandbox.types import SandboxResult
from agent.security.approval import approval_fingerprint
from agent.security.audit import InMemoryAuditSink
from agent.security.manager import SecurityManager
from agent.security.policy import SecurityPolicy
from agent.security.resource_guard import ResourceGuard
from agent.security.types import (
    ActionType,
    ApprovalRequest,
    ApprovalStatus,
    AuthorizationRequest,
    DecisionEffect,
    Resource,
    ResourceSet,
    Subject,
)
from agent.storage.memory import (
    InMemoryApprovalRepository,
    InMemoryExecutionRepository,
)
from agent.tools.builtin import register_command_tools
from agent.tools.executor import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.spec import ToolContext
from agent.utils.exceptions import SandboxError


class FixedApprovalManager:
    def __init__(self, status: ApprovalStatus) -> None:
        self.status = status
        self.requests = []

    def request_approval(self, request):
        self.requests.append(request)
        return self.status


class FakeSandboxRunner:
    def __init__(self) -> None:
        self.calls = []
        self.timed_out = False
        self.error: SandboxError | None = None

    def run(
        self,
        command,
        *,
        ceiling,
        execution_id,
        labels=None,
        remaining_timeout_seconds=None,
    ):
        if self.error is not None:
            raise self.error
        self.calls.append((command, execution_id, labels))
        return SandboxResult(
            sandbox_id="container-1",
            exit_code=0,
            stdout="ok\n",
            stderr="",
            timed_out=self.timed_out,
            output_truncated=False,
            duration_ms=1,
        )


class FailingAuditSink:
    def __init__(self) -> None:
        self.events = []

    def record(self, event) -> None:
        if event.event_type == "high_risk_pre_execution":
            raise RuntimeError("audit unavailable")
        self.events.append(event)


def _authorization_request(tmp_path: Path, execution_id: str) -> AuthorizationRequest:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return AuthorizationRequest(
        subject=Subject("agent"),
        execution_id=execution_id,
        tool_name="run_command",
        action=ActionType.EXECUTE,
        resources=ResourceSet(
            (
                Resource(
                    resource_type="directory",
                    canonical_path=str(workspace),
                    workspace_root=str(workspace),
                    relative_parts=(),
                ),
            )
        ),
        arguments={"command": ["echo", "ok"], "cwd": "."},
    )


def test_approval_fingerprint_is_deterministic_and_execution_bound(tmp_path) -> None:
    request = _authorization_request(tmp_path, "exec-1")
    first = approval_fingerprint(request)
    second = approval_fingerprint(request)
    changed = approval_fingerprint(replace(request, execution_id="exec-2"))

    assert first == second
    assert changed != first


def test_security_manager_requires_approval_for_high_risk_command(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    guard = ResourceGuard((workspace,))
    manager = SecurityManager(
        SecurityPolicy(
            allowed_roots=(workspace,),
            allow_command=True,
            require_command_approval=True,
        ),
        guard,
    )

    decision = manager.authorize(
        _authorization_request(tmp_path, "exec-1")
    )

    assert decision.effect is DecisionEffect.REQUIRE_APPROVAL
    assert decision.approval is not None
    assert decision.approval.execution_id == "exec-1"
    assert decision.approval.expires_at is not None
    assert decision.approval.expires_at > datetime.now(timezone.utc)


def test_explicit_approval_requirement_applies_to_write_operations(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    guard = ResourceGuard((workspace,))
    manager = SecurityManager(
        SecurityPolicy(
            allowed_roots=(workspace,),
            allow_write=True,
        ),
        guard,
    )
    request = replace(
        _authorization_request(tmp_path, "exec-write"),
        tool_name="apply_isolated_changes",
        action=ActionType.WRITE,
        arguments={"paths": ["a.txt"]},
        requires_approval=True,
    )
    decision = manager.authorize(request)

    assert decision.effect is DecisionEffect.REQUIRE_APPROVAL
    assert decision.approval is not None
    assert decision.approval.argument_summary == '{"paths":["a.txt"]}'


def _build_executor(
    tmp_path: Path,
    approval_status: ApprovalStatus,
    *,
    require_approval: bool = True,
    audit_sink=None,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    guard = ResourceGuard((workspace,))
    security = SecurityManager(
        SecurityPolicy(
            allowed_roots=(workspace,),
            allow_command=True,
            require_command_approval=require_approval,
        ),
        guard,
    )
    registry = ToolRegistry()
    register_command_tools(registry)
    executions = InMemoryExecutionRepository()
    approvals = InMemoryApprovalRepository()
    manager = FixedApprovalManager(approval_status)
    runner = FakeSandboxRunner()
    sink = audit_sink or InMemoryAuditSink()
    executor = ToolExecutor(
        registry=registry,
        security_manager=security,
        audit_sink=sink,
        execution_repository=executions,
        sandbox_runner=runner,
        approval_repository=approvals,
        approval_manager=manager,
    )
    context = ToolContext(workspace_root=workspace, resource_guard=guard)
    return executor, context, executions, approvals, manager, runner, sink


def test_approved_command_is_consumed_and_executed_once(tmp_path) -> None:
    executor, context, executions, approvals, manager, runner, audit = (
        _build_executor(tmp_path, ApprovalStatus.APPROVED)
    )
    call = ToolCall(
        id="call-1",
        name="run_command",
        arguments={"command": ["echo", "ok"], "cwd": "."},
    )

    result = executor.execute(call, context)

    assert result.success
    assert len(runner.calls) == 1
    assert len(manager.requests) == 1
    execution = executions.get(result.execution_id)
    assert execution.status is ExecutionStatus.SUCCEEDED
    approval = approvals.get_by_execution(result.execution_id)
    assert approval.status is ApprovalStatus.CONSUMED
    event_types = [event.event_type for event in audit.events]
    assert "approval_approved" in event_types
    assert "high_risk_pre_execution" in event_types


def test_sandbox_timeout_records_unknown_outcome(tmp_path) -> None:
    executor, context, executions, _, _, runner, audit = _build_executor(
        tmp_path,
        ApprovalStatus.APPROVED,
    )
    runner.timed_out = True

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="run_command",
            arguments={"command": ["sleep", "10"], "cwd": "."},
        ),
        context,
    )

    assert not result.success
    assert result.error_code == "sandbox_timeout"
    execution = executions.get(result.execution_id)
    assert execution is not None
    assert execution.status is ExecutionStatus.UNKNOWN
    assert audit.events[-1].event_type == "execution_outcome_unknown"


def test_tool_error_output_and_summary_are_sanitized(tmp_path) -> None:
    executor, context, executions, _, _, runner, audit = _build_executor(
        tmp_path,
        ApprovalStatus.APPROVED,
    )
    runner.error = SandboxError("api_key=supersecretvalue")

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="run_command",
            arguments={"command": ["echo", "x"]},
        ),
        context,
    )

    assert not result.success
    assert "supersecretvalue" not in result.content
    execution = executions.get(result.execution_id)
    assert execution is not None
    assert execution.result_summary is not None
    assert "supersecretvalue" not in execution.result_summary
    assert "[REDACTED]" in execution.result_summary
    assert "supersecretvalue" not in (audit.events[-1].reason or "")


def test_expired_approval_is_marked_expired_and_not_consumable() -> None:
    now = datetime.now(timezone.utc)
    repository = InMemoryApprovalRepository()
    repository.create(
        ApprovalRequest(
            approval_id="approval-expired",
            execution_id="exec-1",
            approval_fingerprint="fingerprint",
            status=ApprovalStatus.APPROVED,
            expires_at=now - timedelta(seconds=1),
        )
    )

    with pytest.raises(ValueError, match="审批已过期"):
        repository.consume(
            "approval-expired",
            execution_id="exec-1",
            approval_fingerprint="fingerprint",
        )

    stored = repository.get_by_execution("exec-1")
    assert stored is not None
    assert stored.status is ApprovalStatus.EXPIRED


def test_rejected_approval_does_not_execute(tmp_path) -> None:
    executor, context, executions, approvals, _, runner, _ = _build_executor(
        tmp_path, ApprovalStatus.REJECTED
    )
    result = executor.execute(
        ToolCall(
            id="call-1",
            name="run_command",
            arguments={"command": ["echo", "no"]},
        ),
        context,
    )

    assert not result.success
    assert result.error_code == "approval_rejected"
    assert runner.calls == []
    execution = executions.get(result.execution_id)
    assert execution.status is ExecutionStatus.DENIED
    approval = approvals.get_by_execution(result.execution_id)
    assert approval.status is ApprovalStatus.REJECTED


def test_pre_execution_audit_failure_cancels_high_risk_execution(tmp_path) -> None:
    audit = FailingAuditSink()
    executor, context, executions, _, _, runner, _ = _build_executor(
        tmp_path,
        ApprovalStatus.APPROVED,
        require_approval=False,
        audit_sink=audit,
    )
    result = executor.execute(
        ToolCall(
            id="call-1",
            name="run_command",
            arguments={"command": ["echo", "no"]},
        ),
        context,
    )

    assert not result.success
    assert result.error_code == "audit_unavailable"
    assert runner.calls == []
    execution = executions.get(result.execution_id)
    assert execution.status is ExecutionStatus.CANCELLED
