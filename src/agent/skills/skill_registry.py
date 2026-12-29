from __future__ import annotations

from agent.utils.exceptions import SkillConflictError

from .schemas import SkillMetadata


class SkillRegistry:
    def __init__(self) -> None:
        self._skills: dict[str, SkillMetadata] = {}

    def register(self, metadata: SkillMetadata) -> None:
        existing = self._skills.get(metadata.name)
        if existing is not None:
            raise SkillConflictError(
                f"Skill 冲突: {metadata.name} "
                f"({existing.source.value} 与 {metadata.source.value})"
            )
        self._skills[metadata.name] = metadata

    def get(self, name: str) -> SkillMetadata:
        try:
            return self._skills[name]
        except KeyError as exc:
            raise KeyError(f"未知 Skill: {name}") from exc

    def all(self) -> tuple[SkillMetadata, ...]:
        return tuple(
            self._skills[name] for name in sorted(self._skills)
        )
