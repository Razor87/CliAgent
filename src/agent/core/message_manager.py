from __future__ import annotations

from collections.abc import Callable, Sequence

from agent.domain.common import (
    Message,
    MessageContextPolicy,
    Role,
    ToolCall,
)
from agent.utils.logger import get_logger


class MessageManager:
    def __init__(
        self,
        *,
        initial: Sequence[Message] = (),
        on_append: Callable[[Message], None] | None = None,
    ) -> None:
        self._messages: list[Message] = list(initial)
        self._on_append = on_append
        self._pending_tool_call_ids: set[str] = set()
        for message in self._messages:
            if message.role is Role.ASSISTANT:
                self._pending_tool_call_ids = {
                    call.id for call in message.tool_calls
                }
            elif message.role is Role.TOOL and message.tool_call_id:
                self._pending_tool_call_ids.discard(message.tool_call_id)
        self.logger = get_logger("agent.core.messages")
        self.logger.debug(
            "message_history_initialized",
            initial_message_count=len(self._messages),
            pending_tool_call_count=len(self._pending_tool_call_ids),
        )

    @property
    def messages(self) -> tuple[Message, ...]:
        return tuple(self._messages)

    @property
    def has_pending_tool_results(self) -> bool:
        return bool(self._pending_tool_call_ids)

    def add_user(self, content: str) -> Message:
        if self._pending_tool_call_ids:
            raise ValueError("仍有工具结果未回填，不能追加新的用户消息")
        message = Message(role=Role.USER, content=content)
        self._append(message)
        self.logger.debug(
            "user_message_added",
            history_message_count=len(self._messages),
            content_chars=len(content),
        )
        return message

    def add_assistant(
        self,
        *,
        content: str | None,
        reasoning_content: str | None = None,
        tool_calls: tuple[ToolCall, ...] = (),
        context_policy: MessageContextPolicy = MessageContextPolicy.INCLUDE,
        truncated: bool = False,
        turn_finish_reason: str | None = None,
        provider_metadata: dict[str, object] | None = None,
    ) -> Message:
        if tool_calls and self._pending_tool_call_ids:
            raise ValueError("仍有上一轮工具结果未回填")
        ids = {call.id for call in tool_calls}
        if len(ids) != len(tool_calls):
            raise ValueError("同一 Assistant 消息中存在重复 Tool Call ID")
        message = Message(
            role=Role.ASSISTANT,
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
            provider_metadata=provider_metadata or {},
            context_policy=context_policy,
            truncated=truncated,
            turn_finish_reason=turn_finish_reason,
        )
        self._append(message)
        self._pending_tool_call_ids = set(ids)
        self.logger.debug(
            "assistant_message_added",
            history_message_count=len(self._messages),
            tool_call_count=len(tool_calls),
            pending_tool_call_count=len(self._pending_tool_call_ids),
            content_chars=len(content or ""),
        )
        return message

    def add_tool_result(self, tool_call_id: str, content: str) -> Message:
        if tool_call_id not in self._pending_tool_call_ids:
            raise ValueError(f"没有待回填的 Tool Call: {tool_call_id}")
        message = Message(
            role=Role.TOOL,
            content=content,
            tool_call_id=tool_call_id,
        )
        self._append(message)
        self._pending_tool_call_ids.remove(tool_call_id)
        self.logger.debug(
            "tool_result_message_added",
            history_message_count=len(self._messages),
            tool_call_id=tool_call_id,
            pending_tool_call_count=len(self._pending_tool_call_ids),
            content_chars=len(content),
        )
        return message

    def _append(self, message: Message) -> None:
        if self._on_append is not None:
            self._on_append(message)
        self._messages.append(message)
