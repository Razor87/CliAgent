"""进程重启后的执行状态恢复。

恢复的目标是消除数据库中的歧义，而不是猜测外部副作用是否成功。
停留 EXECUTING 的记录统一转 UNKNOWN；缺失的 Tool Result 用明确的
“结果未知/不要自动重试”文本补齐，保证下一次模型请求的消息配对合法。
"""

from __future__ import annotations

from dataclasses import dataclass

from agent.domain.common import Message, Role
from agent.domain.execution import (
    ExecutionRecord,
    ExecutionStatus,
)
from agent.security.audit import AuditSink
from agent.security.types import AuditEvent
from agent.storage.interfaces import (
    ExecutionRepository,
    MessageRepository,
)
from agent.utils.logger import get_logger


@dataclass(frozen=True, slots=True)
class ExecutionRecoveryReport:
    """本轮启动恢复处理过的执行和补齐结果。"""

    executions_marked_unknown: tuple[str, ...] = ()
    tool_results_synthesized: tuple[tuple[str, str], ...] = ()


class ExecutionRecoveryService:
    """扫描未完成执行并生成安全的恢复结果。"""

    def __init__(
        self,
        *,
        execution_repository: ExecutionRepository,
        message_repository: MessageRepository,
        audit_sink: AuditSink,
        policy_version: str = "local",
    ) -> None:
        """保存仓储、审计写入器和策略版本。"""
        self.execution_repository = execution_repository
        self.message_repository = message_repository
        self.audit_sink = audit_sink
        self.policy_version = policy_version
        self.logger = get_logger("agent.storage.recovery")

    def recover(self) -> ExecutionRecoveryReport:
        """执行启动恢复并写入相应审计事件。

        对 EXECUTING 记录只转 UNKNOWN，不自动重跑；随后为每个未配对
        tool call 生成显式未知结果，防止模型把缺失结果误判为成功。
        """
        recovered: list[str] = []
        for record in self.execution_repository.list_incomplete():
            if record.status is not ExecutionStatus.EXECUTING:
                continue
            self.execution_repository.transition(
                record.execution_id,
                expected=ExecutionStatus.EXECUTING,
                target=ExecutionStatus.UNKNOWN,
                error="recovered_after_restart",
            )
            recovered.append(record.execution_id)
            self.logger.debug(
                "execution_marked_unknown",
                execution_id=record.execution_id,
                tool_name=record.tool_name,
                previous_status=record.status.value,
                backend_type=record.backend_type,
            )
            self.audit_sink.record(
                AuditEvent(
                    event_type="execution_recovery_unknown",
                    execution_id=record.execution_id,
                    tool_name=record.tool_name,
                    policy_version=self.policy_version,
                    trace_id=record.task_id or record.conversation_id,
                    status=ExecutionStatus.UNKNOWN.value,
                    reason="进程重启时执行尚未完成，无法确认副作用",
                    details={
                        "previous_status": ExecutionStatus.EXECUTING.value,
                        "backend_type": record.backend_type,
                        "logical_call_id": record.logical_call_id,
                    },
                )
            )

        synthesized: list[tuple[str, str]] = []
        for conversation_id, tool_call_id in (
            self.message_repository.list_unpaired_tool_calls()
        ):
            record = self.execution_repository.find_by_tool_call(
                conversation_id,
                tool_call_id,
            )
            self.message_repository.append(
                conversation_id,
                Message(
                    role=Role.TOOL,
                    content=_recovery_tool_result(record),
                    tool_call_id=tool_call_id,
                ),
            )
            synthesized.append((conversation_id, tool_call_id))
            self.logger.debug(
                "tool_result_synthesized",
                conversation_id=conversation_id,
                tool_call_id=tool_call_id,
                execution_id=record.execution_id if record else None,
                status=record.status.value if record else "missing",
            )
            self.audit_sink.record(
                AuditEvent(
                    event_type="tool_result_recovered",
                    execution_id=record.execution_id if record else None,
                    tool_name=record.tool_name if record else "unknown",
                    policy_version=self.policy_version,
                    trace_id=record.task_id if record else conversation_id,
                    status=record.status.value if record else "missing",
                    reason="进程重启后补全缺失的 Tool Result，不会自动重试工具",
                    details={
                        "conversation_id": conversation_id,
                        "logical_call_id": tool_call_id,
                    },
                )
            )

        return ExecutionRecoveryReport(
            executions_marked_unknown=tuple(recovered),
            tool_results_synthesized=tuple(synthesized),
        )


def _recovery_tool_result(
    record: ExecutionRecord | None,
) -> str:
    """根据持久化执行状态生成不会诱导自动重试的恢复结果。"""
    if record is None:
        return (
            "ERROR[tool_outcome_unknown]: 进程重启前没有找到持久化执行记录，"
            "无法确认工具是否执行；不要默认成功或自动重试。"
        )
    if record.status in {
        ExecutionStatus.EXECUTING,
        ExecutionStatus.UNKNOWN,
    }:
        return (
            "ERROR[tool_outcome_unknown]: 工具执行在进程重启前未完成确认，"
            "副作用未知；不要默认成功或自动重试。"
        )
    if record.status is ExecutionStatus.SUCCEEDED:
        return (
            "ERROR[tool_result_missing]: 执行记录显示工具已经成功，但结果在"
            "写回会话前丢失；重试前必须先确认副作用。"
        )
    if record.status is ExecutionStatus.DENIED:
        return "ERROR[tool_denied]: 该工具调用未通过授权，没有执行。"
    if record.status is ExecutionStatus.CANCELLED:
        return (
            "ERROR[tool_cancelled]: 该工具调用已取消；重试前确认是否已有副作用。"
        )
    return (
        "ERROR[tool_execution_failed]: 执行记录显示工具失败，但原始结果未写回"
        "会话；不会自动重试。"
    )
