from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from agent.domain.common import ToolCall
from agent.domain.execution import ExecutionStatus, TaskBudget
from agent.security.audit import InMemoryAuditSink
from agent.security.approval import ConsoleApprovalManager
from agent.security.manager import SecurityManager
from agent.security.output_guard import OutputGuard
from agent.security.policy import SecurityPolicy
from agent.security.resource_guard import ResourceGuard
from agent.storage.memory import InMemoryExecutionRepository
from agent.storage.memory import InMemoryApprovalRepository
from agent.tools.builtin import register_file_tools
from agent.tools.executor import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.spec import ToolContext


def _build(
    tmp_path: Path,
    *,
    allow_write: bool = False,
    allow_delete: bool = False,
    require_delete_approval: bool = True,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "hello.txt").write_text(
        "hello api_key=supersecretvalue",
        encoding="utf-8",
    )
    guard = ResourceGuard((workspace,))
    policy = SecurityPolicy(
        allowed_roots=(workspace,),
        allow_read=True,
        allow_write=allow_write,
        allow_delete=allow_delete,
        require_delete_approval=require_delete_approval,
    )
    manager = SecurityManager(policy, guard)
    registry = ToolRegistry()
    register_file_tools(
        registry,
        enable_write=allow_write,
        enable_delete=allow_delete,
    )
    audit = InMemoryAuditSink()
    repository = InMemoryExecutionRepository()
    executor = ToolExecutor(
        registry=registry,
        security_manager=manager,
        audit_sink=audit,
        execution_repository=repository,
        output_guard=OutputGuard(),
    )
    context = ToolContext(workspace_root=workspace, resource_guard=guard)
    return workspace, executor, audit, repository, context


def test_read_file_executes_with_authorization_and_audit(tmp_path) -> None:
    _, executor, audit, repository, context = _build(tmp_path)

    result = executor.execute(
        ToolCall(id="call-1", name="read_file", arguments={"path": "hello.txt"}),
        context,
    )

    assert result.success
    assert "supersecretvalue" not in result.content
    record = repository.get(result.execution_id)
    assert record is not None
    assert record.status is ExecutionStatus.SUCCEEDED
    assert record.logical_call_id != "call-1"
    assert record.logical_call_id
    assert record.model_tool_call_id == "call-1"
    assert record.idempotency_key is not None
    assert len(record.idempotency_key) == 64
    assert record.owner_instance_id == "local"
    assert record.started_at is not None
    assert record.finished_at is not None
    assert record.lease_expires_at is None
    assert record.result_summary is not None
    assert "supersecretvalue" not in record.result_summary
    assert "[REDACTED]" in record.result_summary
    assert [event.event_type for event in audit.events] == [
        "execution_authorized",
        "execution_started",
        "execution_succeeded",
    ]
    assert all(
        event.policy_version == executor.security_manager.policy_version
        for event in audit.events
    )
    assert {event.trace_id for event in audit.events} == {
        result.execution_id
    }
    assert len({event.span_id for event in audit.events}) == 1


def test_distinct_tool_calls_get_distinct_idempotency_keys(tmp_path) -> None:
    _, executor, _, repository, context = _build(tmp_path)

    first = executor.execute(
        ToolCall(
            id="call-1",
            name="read_file",
            arguments={"path": "hello.txt"},
        ),
        context,
    )
    second = executor.execute(
        ToolCall(
            id="call-2",
            name="read_file",
            arguments={"path": "hello.txt"},
        ),
        context,
    )

    first_record = repository.get(first.execution_id)
    second_record = repository.get(second.execution_id)
    assert first_record.idempotency_key != second_record.idempotency_key
    assert first_record.model_tool_call_id == "call-1"
    assert second_record.model_tool_call_id == "call-2"


def test_path_escape_is_denied_before_execution(tmp_path) -> None:
    _, executor, audit, repository, context = _build(tmp_path)

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="read_file",
            arguments={"path": "../outside.txt"},
        ),
        context,
    )

    assert not result.success
    assert result.error_code == "resource_denied"
    record = repository.get(result.execution_id)
    assert record is not None
    assert record.status is ExecutionStatus.DENIED
    assert audit.events[-1].event_type == "execution_denied"


def test_expired_task_budget_cancels_before_tool_execution(
    tmp_path,
) -> None:
    _, executor, audit, repository, context = _build(tmp_path)
    context = replace(
        context,
        task_budget=TaskBudget(deadline_monotonic=0.0),
    )

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="read_file",
            arguments={"path": "hello.txt"},
        ),
        context,
    )

    assert not result.success
    assert result.error_code == "task_timeout"
    record = repository.get(result.execution_id)
    assert record is not None
    assert record.status is ExecutionStatus.CANCELLED
    assert audit.events[-1].event_type == "execution_cancelled"


def test_invalid_arguments_and_unknown_tool_are_not_executed(tmp_path) -> None:
    _, executor, _, repository, context = _build(tmp_path)

    invalid = executor.execute(
        ToolCall(id="call-1", name="read_file", arguments={}),
        context,
    )
    assert not invalid.success
    assert invalid.error_code == "invalid_tool_call"

    unknown = executor.execute(
        ToolCall(id="call-2", name="delete_file", arguments={"path": "x"}),
        context,
    )
    assert not unknown.success
    assert unknown.error_code == "unknown_tool"
    assert repository.get(unknown.execution_id).status is ExecutionStatus.DENIED


def test_list_directory_returns_entries(tmp_path) -> None:
    workspace, executor, _, _, context = _build(tmp_path)
    (workspace / "sub").mkdir()

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="list_directory",
            arguments={"path": "."},
        ),
        context,
    )

    assert result.success
    assert "hello.txt" in result.content
    assert "sub" in result.content


def test_write_file_is_atomic_and_authorized(tmp_path) -> None:
    workspace, executor, audit, repository, context = _build(
        tmp_path,
        allow_write=True,
    )

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="write_file",
            arguments={"path": "created.txt", "content": "hello"},
        ),
        context,
    )

    assert result.success
    assert (workspace / "created.txt").read_text(encoding="utf-8") == "hello"
    assert repository.get(result.execution_id).status is ExecutionStatus.SUCCEEDED
    assert audit.events[-1].event_type == "execution_succeeded"


def test_write_file_rejects_parent_escape(tmp_path) -> None:
    workspace, executor, _, repository, context = _build(
        tmp_path,
        allow_write=True,
    )

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="write_file",
            arguments={"path": "../outside.txt", "content": "x"},
        ),
        context,
    )

    assert not result.success
    assert result.error_code == "resource_denied"
    assert repository.get(result.execution_id).status is ExecutionStatus.DENIED


def test_delete_file_requires_approval_and_is_audited(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "remove.txt").write_text("x", encoding="utf-8")
    guard = ResourceGuard((workspace,))
    security = SecurityManager(
        SecurityPolicy(
            allowed_roots=(workspace,),
            allow_delete=True,
            require_delete_approval=True,
        ),
        guard,
    )
    registry = ToolRegistry()
    register_file_tools(registry, enable_delete=True)
    audit = InMemoryAuditSink()
    repository = InMemoryExecutionRepository()
    approvals = InMemoryApprovalRepository()
    approval_manager = ConsoleApprovalManager(
        input_fn=lambda _: "y",
        output_fn=lambda _: None,
    )
    executor = ToolExecutor(
        registry=registry,
        security_manager=security,
        audit_sink=audit,
        execution_repository=repository,
        approval_repository=approvals,
        approval_manager=approval_manager,
    )
    context = ToolContext(workspace_root=workspace, resource_guard=guard)

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="delete_file",
            arguments={"path": "remove.txt"},
        ),
        context,
    )

    assert result.success
    assert not (workspace / "remove.txt").exists()
    approval = approvals.get_by_execution(result.execution_id)
    assert approval is not None
    assert approval.status.value == "consumed"
    assert "high_risk_pre_execution" in [
        event.event_type for event in audit.events
    ]
