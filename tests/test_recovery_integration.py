from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agent.bootstrap import build_application
from agent.core.message_manager import MessageManager
from agent.domain.common import Message, Role, ToolCall
from agent.domain.execution import ExecutionRecord, ExecutionStatus
from agent.storage.database import Database
from agent.storage.repositories import (
    SQLiteExecutionRepository,
    SQLiteMessageRepository,
)
from agent.utils.exceptions import StorageError


def test_bootstrap_recovers_execution_and_enforces_instance_lock(
    tmp_path,
) -> None:
    data_dir = tmp_path / "data"
    database = Database(data_dir / "agent.db")
    database.initialize()
    messages = SQLiteMessageRepository(database)
    executions = SQLiteExecutionRepository(database)
    call = ToolCall(
        id="call-crash",
        name="read_file",
        arguments={"path": "README.md"},
    )
    messages.append(
        "conv-recover",
        Message(role=Role.ASSISTANT, tool_calls=(call,)),
    )
    executions.create(
        ExecutionRecord(
            execution_id="exec-crash",
            tool_name="read_file",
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

    application = build_application(
        env={"DEEPSEEK_API_KEY": "test-secret"},
        data_dir=data_dir,
        client_factory=lambda **_: object(),
    )
    try:
        record = application.execution_repository.get("exec-crash")
        assert record is not None
        assert record.status is ExecutionStatus.UNKNOWN
        assert record.lease_expires_at is None

        repaired = application.message_repository.list("conv-recover")
        assert repaired[-1].role is Role.TOOL
        assert repaired[-1].tool_call_id == "call-crash"
        manager = MessageManager(initial=repaired)
        assert not manager.has_pending_tool_results

        with pytest.raises(StorageError, match="另一个 Agent 实例"):
            build_application(
                env={"DEEPSEEK_API_KEY": "test-secret"},
                data_dir=data_dir,
                client_factory=lambda **_: object(),
            )
    finally:
        application.close()
