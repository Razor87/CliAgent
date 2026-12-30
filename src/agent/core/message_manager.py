"""对话消息的追加、配对和持久化协调。

MessageManager 维护一条会话内的消息顺序，并额外跟踪尚未回填结果的
tool call。AgentLoop 在追加下一条 Assistant 或 User 消息前依赖该状态，
避免产生缺少 tool result 的非法对话历史。
"""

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
    """不可任意重排的消息列表管理器。

    `initial` 可以是 Storage 恢复出的历史消息；`on_append` 用于逐条持久化。
    初始化时会重新计算 pending tool call，使进程重启后仍能识别未完成配对。
    """

    def __init__(
        self,
        *,
        initial: Sequence[Message] = (),
        on_append: Callable[[Message], None] | None = None,
    ) -> None:
        """复制初始消息并重建待回填工具调用集合。"""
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
        """返回只读消息快照，调用方不能直接修改内部列表。"""
        return tuple(self._messages)

    @property
    def has_pending_tool_results(self) -> bool:
        """是否仍存在尚未追加 TOOL 结果的工具调用。"""
        return bool(self._pending_tool_call_ids)

    def add_user(self, content: str) -> Message:
        """追加用户消息；存在未配对工具调用时拒绝追加。"""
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
        """追加 Assistant 消息，并登记本轮需要回填结果的工具调用 ID。"""
        if tool_calls and self._pending_tool_call_ids:
            raise ValueError("仍有上一轮工具结果未回填")
        ids = {call.id for call in tool_calls}
        if len(ids) != len(tool_calls):
            # 重复 ID 会让后续 Tool Result 无法确定应配对到哪次调用。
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
        # 只有最新的 Assistant 工具调用集合需要等待结果。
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
        """追加一条 Tool Result，并要求它对应一个待回填的调用 ID。"""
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
        """先持久化再更新内存列表，确保写入异常不会留下内存/存储分歧。"""
        if self._on_append is not None:
            self._on_append(message)
        self._messages.append(message)
