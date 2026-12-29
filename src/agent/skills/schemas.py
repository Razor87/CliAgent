from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Mapping


class SkillSource(str, Enum):
    BUILT_IN = "builtin"
    USER = "user"


class SkillCallMode(str, Enum):
    AUTOMATIC = "automatic"
    MANUAL = "manual"
    BOTH = "both"


@dataclass(frozen=True, slots=True)
class SkillMetadata:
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
    skill_id: str
    version: str
    source: SkillSource
    manifest_hash: str
    files: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class LoadedSkill:
    metadata: SkillMetadata
    manifest: SkillManifest
    snapshot_root: Path
    body: str
