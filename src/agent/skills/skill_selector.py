"""根据用户输入和调用模式选择 Skills。

手动指定优先，但仍校验 Skill 是否允许手动调用；自动选择使用名称、关键词
和描述词交集打分，并按上限截断。选择结果只是候选元数据，真正执行前还会
经过加载和快照校验。
"""

from __future__ import annotations

import re

from agent.utils.exceptions import SkillSelectionError
from agent.utils.logger import get_logger

from .schemas import SkillCallMode, SkillMetadata
from .skill_registry import SkillRegistry

_WORD_RE = re.compile(r"[A-Za-z0-9_]{3,}")


class SkillSelector:
    """手动/自动 Skill 选择器。"""

    def __init__(self, *, max_selected: int = 2) -> None:
        """限制一次请求最多注入的 Skill 数量。"""
        self.max_selected = max_selected
        self.logger = get_logger("agent.skills.selector")

    def select(
        self,
        registry: SkillRegistry,
        prompt: str,
        *,
        manual_names: tuple[str, ...] = (),
    ) -> tuple[SkillMetadata, ...]:
        """选择本次请求使用的 Skill。

        手动选择不允许自动-only Skill，也不允许重复消耗名额；自动模式只
        考虑允许自动调用的 Skill，并优先匹配名称、关键词和描述词。
        """
        if manual_names:
            self.logger.debug(
                "skill_manual_selection_started",
                requested_count=len(manual_names),
                max_selected=self.max_selected,
            )
            selected: list[SkillMetadata] = []
            seen: set[str] = set()
            # 去重后才计数，避免重复传入同名 Skill 绕开 max_selected。
            for name in manual_names:
                if name in seen:
                    continue
                try:
                    skill = registry.get(name)
                except KeyError as exc:
                    raise SkillSelectionError(str(exc)) from exc
                if skill.call_mode is SkillCallMode.AUTOMATIC:
                    raise SkillSelectionError(
                        f"Skill {name!r} 不支持手动选择"
                    )
                selected.append(skill)
                seen.add(name)
            self.logger.debug(
                "skill_manual_selection_finished",
                selected_names=[item.name for item in selected],
                selected_count=len(selected),
            )
            return tuple(selected[: self.max_selected])

        scored: list[tuple[int, str, SkillMetadata]] = []
        lowered = prompt.lower()
        prompt_words = set(_WORD_RE.findall(lowered))
        for skill in registry.all():
            if skill.call_mode not in {
                SkillCallMode.AUTOMATIC,
                SkillCallMode.BOTH,
            }:
                continue
            score = 0
            # 名称命中权重最高，关键词其次，描述词交集作为弱信号。
            if skill.name.lower() in lowered:
                score += 5
            for keyword in skill.keywords:
                if keyword.lower() in lowered:
                    score += 3
            description_words = set(
                _WORD_RE.findall(skill.description.lower())
            )
            score += len(prompt_words.intersection(description_words))
            if score > 0:
                scored.append((score, skill.name, skill))
        scored.sort(key=lambda item: (-item[0], item[1]))
        self.logger.debug(
            "skill_auto_selection_finished",
            candidate_count=len(scored),
            selected_names=[
                item[2].name for item in scored[: self.max_selected]
            ],
            selected_scores=[
                item[0] for item in scored[: self.max_selected]
            ],
        )
        return tuple(
            item[2] for item in scored[: self.max_selected]
        )
