from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence

from agent.domain.common import Message, Role


class Summarizer(Protocol):
    def summarize(self, messages: Sequence[Message]) -> str: ...


@dataclass(frozen=True, slots=True)
class DeterministicSummarizer:
    max_chars: int = 1200
    per_message_chars: int = 240
    minimum_source_chars: int = 2000

    def __post_init__(self) -> None:
        if self.max_chars <= 0:
            raise ValueError("max_chars 必须大于 0")
        if self.per_message_chars <= 0:
            raise ValueError("per_message_chars 必须大于 0")
        if self.minimum_source_chars < 0:
            raise ValueError("minimum_source_chars 不能小于 0")

    @property
    def source_size(self) -> int:
        return self.minimum_source_chars

    def summarize(self, messages: Sequence[Message]) -> str:
        lines = [
            line
            for message in messages
            if (line := self._message_line(message))
        ]
        if not lines:
            return ""
        selected: list[str] = []
        used = 0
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
        if len(text) <= limit:
            return text
        marker = "...[cut]"
        return text[: max(1, limit - len(marker))] + marker

    def _compact(self, text: str) -> str:
        return self._clip(" ".join(text.split()), self.per_message_chars)
