"""SQLite 会话表的基本读写。"""

from __future__ import annotations

from datetime import datetime, timezone

from agent.storage.database import Database


class SQLiteConversationRepository:
    """维护 conversation_id 的存在性和标题。"""

    def __init__(self, database: Database) -> None:
        """注入数据库访问对象。"""
        self.database = database

    def ensure(self, conversation_id: str, title: str | None = None) -> None:
        """幂等创建会话；已存在时不覆盖原记录。"""
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO conversations(
                    conversation_id, title, created_at, updated_at
                ) VALUES (?, ?, ?, ?)
                """,
                (conversation_id, title, now, now),
            )

    def exists(self, conversation_id: str) -> bool:
        """判断会话 ID 是否已存在。"""
        connection = self.database.connect()
        try:
            row = connection.execute(
                "SELECT 1 FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            return row is not None
        finally:
            connection.close()
