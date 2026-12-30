"""从持久化历史中构造当前模型请求可见的消息视图。

持久化历史需要保留审计和展示信息，但不一定都应回放给模型。本模块只做
无副作用的策略过滤：永远跳过 OMIT，普通消息保留；被标记为
CONTINUATION_ONLY 的截断轮次仅在用户明确说“继续”时回到上下文。
"""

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
    """返回不修改持久化历史的上下文安全消息视图。"""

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
            # 只有紧邻当前“继续”指令的上一轮截断消息允许恢复进上下文。
            selected.append(message)
    return tuple(selected)


def is_explicit_continuation(prompt: str) -> bool:
    """判断用户输入是否为明确的续写指令，而不是普通新问题。"""
    normalized = re.sub(r"[\s，。！？.!?,:：;；]+", " ", prompt)
    normalized = " ".join(normalized.casefold().split())
    return normalized in _CONTINUATION_PROMPTS


def _last_user_index(messages: Sequence[Message]) -> int | None:
    """查找最后一条用户消息的位置，用于限定续写上下文范围。"""
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].role is Role.USER:
            return index
    return None
