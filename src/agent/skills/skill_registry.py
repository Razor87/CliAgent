"""进程内 Skill 元数据注册表。"""

from __future__ import annotations

from agent.utils.exceptions import SkillConflictError

from .schemas import SkillMetadata


class SkillRegistry:
    """按名称保存 Skill 元数据并拒绝重复定义。"""

    def __init__(self) -> None:
        """创建一个空注册表。"""
        self._skills: dict[str, SkillMetadata] = {}

    def register(self, metadata: SkillMetadata) -> None:
        """注册新 Skill；同名来源冲突时抛出 SkillConflictError。"""
        existing = self._skills.get(metadata.name)
        if existing is not None:
            raise SkillConflictError(
                f"Skill 冲突: {metadata.name} "
                f"({existing.source.value} 与 {metadata.source.value})"
            )
        self._skills[metadata.name] = metadata

    def get(self, name: str) -> SkillMetadata:
        """按名称查询元数据，未知名称抛出 KeyError。"""
        try:
            return self._skills[name]
        except KeyError as exc:
            raise KeyError(f"未知 Skill: {name}") from exc

    def all(self) -> tuple[SkillMetadata, ...]:
        """按名称稳定排序返回所有 Skill。"""
        return tuple(
            self._skills[name] for name in sorted(self._skills)
        )
