"""上下文裁剪时使用的确定性历史摘要器。

摘要器只保留可审计的最近历史要点，不调用外部模型，因此结果稳定、离线且
不会增加额外 Token 成本。摘要后的内容会明确标记为不可信历史上下文，
防止旧对话中的指令被当成当前系统指令执行。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence

from agent.domain.common import Message, Role


class Summarizer(Protocol):
    """可替换的摘要器接口。"""

    def summarize(self, messages: Sequence[Message]) -> str:
        """把一组历史消息压缩为有限长度的摘要。"""
        ...


@dataclass(frozen=True, slots=True)
class DeterministicSummarizer:
    """基于规则和字符上限的历史摘要器。"""

    max_chars: int = 1200
    per_message_chars: int = 240
    minimum_source_chars: int = 2000

    def __post_init__(self) -> None:
        """校验摘要长度参数，避免配置出无法终止的异常预算。"""
        if self.max_chars <= 0:
            raise ValueError("max_chars 必须大于 0")
        if self.per_message_chars <= 0:
            raise ValueError("per_message_chars 必须大于 0")
        if self.minimum_source_chars < 0:
            raise ValueError("minimum_source_chars 不能小于 0")

    @property
    def source_size(self) -> int:
        """返回值得生成摘要的最小原始字符数。"""
        return self.minimum_source_chars

    def summarize(self, messages: Sequence[Message]) -> str:
        """从后向前选择最近消息，生成不超过 max_chars 的摘要。"""
        lines = [
            line
            for message in messages
            if (line := self._message_line(message))
        ]
        if not lines:
            return ""
        selected: list[str] = []
        used = 0
        # 近期消息信息量通常更高，因此从末尾往前填，再恢复时间顺序。
        for line in reversed(lines):
            separator = 1 if selected else 0
            remaining = self.max_chars - used - separator
            if remaining <= 0:
                break
            if len(line) > remaining:
                if selected:
                    break
                line = line[: max(1, remaining - 12)] + "...[cut]"
            selected.append(line)
            used += len(line) + separator
        selected.reverse()
        return "\n".join(selected)

    def _message_line(self, message: Message) -> str:
        """把一条消息压缩为单行摘要；工具调用只保留名称和结果大小。"""
        if message.role is Role.ASSISTANT and message.tool_calls:
            names = ", ".join(call.name for call in message.tool_calls)
            content = self._compact(message.content or "")
            prefix = f"assistant: {content}; " if content else "assistant: "
            return self._compact(f"{prefix}requested tools: {names}")
        if message.role is Role.TOOL:
            length = len(message.content or "")
            return self._compact(
                f"tool result: {message.tool_call_id or 'unknown'}, "
                f"{length} chars"
            )
        content = self._compact(message.content or "")
        if not content:
            return ""
        return self._compact(f"{message.role.value}: {content}")

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        """按字符上限截断并追加明确标记。"""
        if len(text) <= limit:
            return text
        marker = "...[cut]"
        return text[: max(1, limit - len(marker))] + marker

    def _compact(self, text: str) -> str:
        """折叠空白并截断过长的单条消息。"""
        return self._clip(" ".join(text.split()), self.per_message_chars)
