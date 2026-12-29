from __future__ import annotations

import json
from datetime import datetime, timezone

from agent.domain.common import (
    Message,
    MessageContextPolicy,
    Role,
    ToolCall,
)
from agent.storage.database import Database


class SQLiteMessageRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def append(self, conversation_id: str, message: Message) -> int:
        now = datetime.now(timezone.utc).isoformat()
        tool_calls_json = (
            json.dumps(
                [
                    {
                        "id": call.id,
                        "name": call.name,
                        "arguments": dict(call.arguments),
                    }
                    for call in message.tool_calls
                ],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if message.tool_calls
            else None
        )
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO conversations(
                    conversation_id, created_at, updated_at
                ) VALUES (?, ?, ?)
                """,
                (conversation_id, now, now),
            )
            row = connection.execute(
                """
                SELECT COALESCE(MAX(sequence_no), -1) + 1 AS next_sequence
                FROM messages
                WHERE conversation_id = ?
                """,
                (conversation_id,),
            ).fetchone()
            sequence = int(row["next_sequence"])
            connection.execute(
                """
                INSERT INTO messages(
                    conversation_id,
                    sequence_no,
                    role,
                    content,
                    reasoning_content,
                    tool_calls_json,
                    tool_call_id,
                    name,
                    provider_metadata_json,
                    context_policy,
                    truncated,
                    turn_finish_reason,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    conversation_id,
                    sequence,
                    message.role.value,
                    message.content,
                    message.reasoning_content,
                    tool_calls_json,
                    message.tool_call_id,
                    message.name,
                    json.dumps(
                        dict(message.provider_metadata),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    message.context_policy.value,
                    int(message.truncated),
                    message.turn_finish_reason,
                    now,
                ),
            )
            connection.execute(
                "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                (now, conversation_id),
            )
        return sequence

    def list(self, conversation_id: str) -> tuple[Message, ...]:
        connection = self.database.connect()
        try:
            rows = connection.execute(
                """
                SELECT *
                FROM messages
                WHERE conversation_id = ?
                ORDER BY sequence_no ASC
                """,
                (conversation_id,),
            ).fetchall()
        finally:
            connection.close()
        return tuple(_row_to_message(row) for row in rows)

    def list_unpaired_tool_calls(
        self,
    ) -> tuple[tuple[str, str], ...]:
        connection = self.database.connect()
        try:
            rows = connection.execute(
                """
                SELECT conversation_id, role, tool_calls_json, tool_call_id
                FROM messages
                ORDER BY conversation_id ASC, sequence_no ASC
                """
            ).fetchall()
        finally:
            connection.close()

        pending: dict[str, list[str]] = {}
        current_conversation: str | None = None
        current_pending: list[str] = []
        for row in rows:
            conversation_id = row["conversation_id"]
            if conversation_id != current_conversation:
                if current_conversation is not None:
                    pending[current_conversation] = current_pending
                current_conversation = conversation_id
                current_pending = []
            role = Role(row["role"])
            if role is Role.ASSISTANT:
                raw_calls = row["tool_calls_json"]
                if raw_calls:
                    current_pending = [
                        str(item["id"])
                        for item in json.loads(raw_calls)
                        if isinstance(item, dict) and item.get("id")
                    ]
                else:
                    current_pending = []
            elif role is Role.TOOL and row["tool_call_id"]:
                tool_call_id = str(row["tool_call_id"])
                if tool_call_id in current_pending:
                    current_pending.remove(tool_call_id)
        if current_conversation is not None:
            pending[current_conversation] = current_pending

        return tuple(
            (conversation_id, tool_call_id)
            for conversation_id, tool_call_ids in pending.items()
            for tool_call_id in tool_call_ids
        )


def _row_to_message(row) -> Message:
    raw_calls = row["tool_calls_json"]
    tool_calls: list[ToolCall] = []
    if raw_calls:
        for item in json.loads(raw_calls):
            tool_calls.append(
                ToolCall(
                    id=item["id"],
                    name=item["name"],
                    arguments=dict(item["arguments"]),
                )
            )
    metadata_raw = row["provider_metadata_json"]
    return Message(
        role=Role(row["role"]),
        content=row["content"],
        reasoning_content=row["reasoning_content"],
        tool_calls=tuple(tool_calls),
        tool_call_id=row["tool_call_id"],
        name=row["name"],
        provider_metadata=dict(json.loads(metadata_raw)) if metadata_raw else {},
        context_policy=MessageContextPolicy(
            row["context_policy"] or MessageContextPolicy.INCLUDE.value
        ),
        truncated=bool(row["truncated"]),
        turn_finish_reason=row["turn_finish_reason"],
    )
