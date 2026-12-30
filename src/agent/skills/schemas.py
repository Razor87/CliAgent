"""Skill 元数据、来源、调用模式和加载快照结构。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Mapping


class SkillSource(str, Enum):
    """Skill 来源；决定脚本是否默认受信任。"""

    BUILT_IN = "builtin"
    USER = "user"


class SkillCallMode(str, Enum):
    """Skill 可由自动匹配、手动选择或两者触发。"""

    AUTOMATIC = "automatic"
    MANUAL = "manual"
    BOTH = "both"


@dataclass(frozen=True, slots=True)
class SkillMetadata:
    """发现阶段得到的 Skill 描述信息。"""

    name: str
    description: str
    version: str
    call_mode: SkillCallMode
    source: SkillSource
    root_path: Path
    keywords: tuple[str, ...] = ()
    scripts_allowed: bool = True
    interpreter: str = "python3"


@dataclass(frozen=True, slots=True)
class SkillManifest:
    """不可变快照的文件哈希清单，用于验证实际执行内容。"""

    skill_id: str
    version: str
    source: SkillSource
    manifest_hash: str
    files: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class LoadedSkill:
    """已创建/验证快照的 Skill，正文只从该快照读取。"""

    metadata: SkillMetadata
    manifest: SkillManifest
    snapshot_root: Path
    body: str
