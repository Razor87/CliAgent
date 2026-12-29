from __future__ import annotations

import re
from collections.abc import Sequence

from agent.domain.common import Message, MessageContextPolicy, Role


_CONTINUATION_PROMPTS = frozenset(
    {
        "continue",
        "continue please",
        "go on",
        "keep going",
        "please continue",
        "接着来",
        "接着说",
        "继续",
        "继续写",
        "继续生成",
        "继续输出",
        "请继续",
    }
)


def select_context_messages(
    messages: Sequence[Message],
) -> tuple[Message, ...]:
    """Return the context-safe view without mutating persisted history."""

    last_user_index = _last_user_index(messages)
    continuation = (
        last_user_index is not None
        and is_explicit_continuation(
            messages[last_user_index].content or ""
        )
    )
    selected: list[Message] = []
    for index, message in enumerate(messages):
        policy = message.context_policy
        if policy is MessageContextPolicy.INCLUDE:
            selected.append(message)
            continue
        if policy is MessageContextPolicy.OMIT:
            continue
        if (
            continuation
            and last_user_index is not None
            and index == last_user_index - 1
        ):
            selected.append(message)
    return tuple(selected)


def is_explicit_continuation(prompt: str) -> bool:
    normalized = re.sub(r"[\s，。！？.!?,:：;；]+", " ", prompt)
    normalized = " ".join(normalized.casefold().split())
    return normalized in _CONTINUATION_PROMPTS


def _last_user_index(messages: Sequence[Message]) -> int | None:
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].role is Role.USER:
            return index
    return None
