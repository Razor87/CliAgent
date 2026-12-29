from __future__ import annotations

from datetime import datetime, timezone

from agent.storage.database import Database


class SQLiteConversationRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def ensure(self, conversation_id: str, title: str | None = None) -> None:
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
        connection = self.database.connect()
        try:
            row = connection.execute(
                "SELECT 1 FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            return row is not None
        finally:
            connection.close()
