"""SQLite 连接、事务和版本化迁移。

数据库只负责持久化一致性，不能回滚 Docker、文件写入等外部副作用。
连接统一启用外键、busy_timeout、WAL 和显式 BEGIN IMMEDIATE，以适配
单机 Agent 的短事务并发；长耗时模型/沙箱操作不得放在事务内。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from agent.utils.logger import get_logger

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


class Database:
    """应用 SQLite 文件和迁移目录的访问入口。"""

    def __init__(self, path: Path) -> None:
        """固定数据库绝对路径和内置迁移目录。"""
        self.path = Path(path).resolve()
        self.migrations_dir = MIGRATIONS_DIR

    def connect(self) -> sqlite3.Connection:
        """创建已启用外键、WAL 和忙等待的连接。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.path,
            timeout=5.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """提供自动提交/回滚的短事务。"""
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except Exception:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        """按版本顺序应用尚未执行的 SQL 迁移。"""
        applied_now: list[str] = []
        with self.transaction() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            applied = {
                row["version"]
                for row in connection.execute(
                    "SELECT version FROM schema_migrations"
                )
            }
            for migration in sorted(self.migrations_dir.glob("*.sql")):
                version = migration.stem
                if version in applied:
                    continue
                for statement in migration.read_text(
                    encoding="utf-8"
                ).split(";"):
                    statement = statement.strip()
                    if statement:
                        connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (version, _utc_now()),
                )
                applied_now.append(version)
        get_logger("agent.storage").debug(
            "database_migrations_applied",
            migrations=applied_now,
            schema_version=self.schema_version(),
        )

    def schema_version(self) -> str | None:
        """返回当前最新迁移版本；尚未初始化时返回 None。"""
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1"
            ).fetchone()
            return None if row is None else str(row["version"])
        finally:
            connection.close()


def _utc_now() -> str:
    """返回带时区的 UTC ISO 时间字符串。"""
    return datetime.now(timezone.utc).isoformat()
