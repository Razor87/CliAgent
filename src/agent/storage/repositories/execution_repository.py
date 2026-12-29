from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone

from agent.domain.execution import (
    ExecutionRecord,
    ExecutionStatus,
    INACTIVE_EXECUTION_STATUSES,
    validate_transition,
)
from agent.storage.database import Database
from agent.utils.logger import get_logger


class SQLiteExecutionRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.logger = get_logger("agent.storage.execution")

    def create(self, record: ExecutionRecord) -> ExecutionRecord:
        now = datetime.now(timezone.utc)
        stored = replace(
            record,
            created_at=record.created_at or now,
            updated_at=record.updated_at or now,
        )
        with self.database.transaction() as connection:
            if stored.conversation_id:
                now_text = stored.created_at.isoformat()
                connection.execute(
                    """
                    INSERT OR IGNORE INTO conversations(
                        conversation_id, created_at, updated_at
                    ) VALUES (?, ?, ?)
                    """,
                    (stored.conversation_id, now_text, now_text),
                )
            connection.execute(
                """
                INSERT INTO tool_executions(
                    execution_id,
                    task_id,
                    conversation_id,
                    tool_name,
                    status,
                    approval_id,
                    logical_call_id,
                    model_tool_call_id,
                    idempotency_key,
                    backend_type,
                    backend_execution_id,
                    backend_labels_json,
                    error,
                    result_summary,
                    owner_instance_id,
                    lease_expires_at,
                    started_at,
                    finished_at,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stored.execution_id,
                    stored.task_id,
                    stored.conversation_id,
                    stored.tool_name,
                    stored.status.value,
                    stored.approval_id,
                    stored.logical_call_id,
                    stored.model_tool_call_id,
                    stored.idempotency_key,
                    stored.backend_type,
                    stored.backend_execution_id,
                    json.dumps(
                        dict(stored.backend_labels),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    stored.error,
                    stored.result_summary,
                    stored.owner_instance_id,
                    _iso(stored.lease_expires_at),
                    _iso(stored.started_at),
                    _iso(stored.finished_at),
                    stored.created_at.isoformat(),
                    stored.updated_at.isoformat(),
                ),
            )
        self.logger.debug(
            "execution_record_created",
            execution_id=stored.execution_id,
            tool_name=stored.tool_name,
            status=stored.status.value,
            task_id=stored.task_id,
            conversation_id=stored.conversation_id,
        )
        return stored

    def get(self, execution_id: str) -> ExecutionRecord | None:
        connection = self.database.connect()
        try:
            row = connection.execute(
                "SELECT * FROM tool_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
        finally:
            connection.close()
        return None if row is None else _row_to_record(row)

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
        now = datetime.now(timezone.utc)
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM tool_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"未知 execution_id: {execution_id}")
            current = _row_to_record(row)
            if current.status is not expected:
                raise ValueError(
                    f"状态冲突: expected={expected.value}, current={current.status.value}"
                )
            validate_transition(current.status, target)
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
            cursor = connection.execute(
                """
                UPDATE tool_executions
                SET status = ?,
                    error = ?,
                    result_summary = ?,
                    owner_instance_id = ?,
                    lease_expires_at = ?,
                    started_at = ?,
                    finished_at = ?,
                    updated_at = ?
                WHERE execution_id = ? AND status = ?
                """,
                (
                    target.value,
                    error,
                    summary,
                    owner,
                    _iso(lease),
                    _iso(started),
                    _iso(finished),
                    now.isoformat(),
                    execution_id,
                    expected.value,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("并发状态更新冲突")
        self.logger.debug(
            "execution_state_transitioned",
            execution_id=execution_id,
            previous_status=current.status.value,
            target_status=target.value,
            owner_instance_id=owner,
            error=error,
        )
        return replace(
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

    def find_by_tool_call(
        self,
        conversation_id: str,
        tool_call_id: str,
    ) -> ExecutionRecord | None:
        connection = self.database.connect()
        try:
            row = connection.execute(
                """
                SELECT *
                FROM tool_executions
                WHERE conversation_id = ? AND model_tool_call_id = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (conversation_id, tool_call_id),
            ).fetchone()
        finally:
            connection.close()
        return None if row is None else _row_to_record(row)

    def list_incomplete(self) -> tuple[ExecutionRecord, ...]:
        connection = self.database.connect()
        try:
            rows = connection.execute(
                """
                SELECT *
                FROM tool_executions
                WHERE status IN (?, ?)
                ORDER BY created_at ASC
                """,
                (
                    ExecutionStatus.EXECUTING.value,
                    ExecutionStatus.UNKNOWN.value,
                ),
            ).fetchall()
        finally:
            connection.close()
        records = tuple(_row_to_record(row) for row in rows)
        self.logger.debug(
            "incomplete_executions_loaded",
            count=len(records),
        )
        return records

    def attach_backend(
        self,
        execution_id: str,
        *,
        backend_type: str,
        backend_execution_id: str,
        backend_labels: dict[str, str],
    ) -> ExecutionRecord:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE tool_executions
                SET backend_type = ?,
                    backend_execution_id = ?,
                    backend_labels_json = ?,
                    updated_at = ?
                WHERE execution_id = ?
                """,
                (
                    backend_type,
                    backend_execution_id,
                    json.dumps(
                        backend_labels,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    now,
                    execution_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"未知 execution_id: {execution_id}")
            row = connection.execute(
                "SELECT * FROM tool_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
        assert row is not None
        self.logger.debug(
            "execution_backend_attached",
            execution_id=execution_id,
            backend_type=backend_type,
            backend_execution_id=backend_execution_id,
        )
        return _row_to_record(row)


def _row_to_record(row) -> ExecutionRecord:
    return ExecutionRecord(
        execution_id=row["execution_id"],
        tool_name=row["tool_name"],
        status=ExecutionStatus(row["status"]),
        task_id=row["task_id"],
        conversation_id=row["conversation_id"],
        approval_id=row["approval_id"],
        logical_call_id=row["logical_call_id"],
        model_tool_call_id=row["model_tool_call_id"],
        idempotency_key=row["idempotency_key"],
        backend_type=row["backend_type"],
        backend_execution_id=row["backend_execution_id"],
        backend_labels=dict(json.loads(row["backend_labels_json"] or "{}")),
        error=row["error"],
        result_summary=row["result_summary"],
        owner_instance_id=row["owner_instance_id"],
        lease_expires_at=_from_iso(row["lease_expires_at"]),
        started_at=_from_iso(row["started_at"]),
        finished_at=_from_iso(row["finished_at"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _from_iso(value: str | None) -> datetime | None:
    return None if not value else datetime.fromisoformat(value)
