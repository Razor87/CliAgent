from __future__ import annotations

import json
from datetime import datetime, timezone

from agent.security.types import AuditEvent
from agent.storage.database import Database


class SQLiteAuditRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def record(self, event: AuditEvent) -> None:
        timestamp = event.timestamp or datetime.now(timezone.utc)
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO audit_logs(
                    event_type,
                    execution_id,
                    tool_name,
                    policy_version,
                    trace_id,
                    span_id,
                    decision,
                    reason,
                    resource_paths_json,
                    status,
                    details_json,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_type,
                    event.execution_id,
                    event.tool_name,
                    event.policy_version,
                    event.trace_id,
                    event.span_id,
                    event.decision,
                    event.reason,
                    json.dumps(
                        list(event.resource_paths),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    event.status,
                    json.dumps(
                        dict(event.details),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    timestamp.isoformat(),
                ),
            )

    def list_by_execution(self, execution_id: str) -> tuple[AuditEvent, ...]:
        connection = self.database.connect()
        try:
            rows = connection.execute(
                """
                SELECT *
                FROM audit_logs
                WHERE execution_id = ?
                ORDER BY event_id ASC
                """,
                (execution_id,),
            ).fetchall()
        finally:
            connection.close()
        return tuple(
            AuditEvent(
                event_type=row["event_type"],
                execution_id=row["execution_id"],
                tool_name=row["tool_name"],
                policy_version=row["policy_version"],
                trace_id=row["trace_id"],
                span_id=row["span_id"],
                decision=row["decision"],
                reason=row["reason"],
                resource_paths=tuple(
                    json.loads(row["resource_paths_json"] or "[]")
                ),
                status=row["status"],
                timestamp=datetime.fromisoformat(row["created_at"]),
                details=dict(json.loads(row["details_json"] or "{}")),
            )
            for row in rows
        )
