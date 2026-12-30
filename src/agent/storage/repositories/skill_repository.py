"""SQLite Skill 脚本调用审计记录。"""

from __future__ import annotations

from datetime import datetime, timezone

from agent.storage.database import Database
from agent.storage.interfaces import SkillInvocationRecord


class SQLiteSkillInvocationRepository:
    """保存 Skill 版本、快照哈希和脚本路径等调用上下文。"""

    def __init__(self, database: Database) -> None:
        """注入数据库访问对象。"""
        self.database = database

    def record(self, invocation: SkillInvocationRecord) -> int:
        """追加调用记录并返回自增 invocation_id。"""
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO skill_invocations(
                    skill_id,
                    skill_version,
                    manifest_hash,
                    call_mode,
                    task_id,
                    execution_id,
                    script_path,
                    status,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    invocation.skill_id,
                    invocation.skill_version,
                    invocation.manifest_hash,
                    invocation.call_mode,
                    invocation.task_id,
                    invocation.execution_id,
                    invocation.script_path,
                    invocation.status,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            return int(cursor.lastrowid)

    def list_by_execution(
        self, execution_id: str
    ) -> tuple[SkillInvocationRecord, ...]:
        """返回指定执行关联的 Skill 调用记录。"""
        connection = self.database.connect()
        try:
            rows = connection.execute(
                """
                SELECT *
                FROM skill_invocations
                WHERE execution_id = ?
                ORDER BY invocation_id ASC
                """,
                (execution_id,),
            ).fetchall()
        finally:
            connection.close()
        return tuple(
            SkillInvocationRecord(
                skill_id=row["skill_id"],
                skill_version=row["skill_version"] or "",
                manifest_hash=row["manifest_hash"] or "",
                call_mode=row["call_mode"] or "",
                task_id=row["task_id"],
                execution_id=row["execution_id"] or "",
                script_path=row["script_path"] or "",
                status=row["status"],
            )
            for row in rows
        )
