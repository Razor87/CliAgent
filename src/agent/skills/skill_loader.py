"""Skill 发现、快照、哈希校验和脚本路径约束。

Skill 文件来自外部目录，属于潜在不可信输入。加载器会拒绝符号链接，
为全部文件计算 SHA-256 manifest，创建只读快照，并在脚本执行前重新核对
相对路径和哈希，防止检查后被替换（TOCTOU）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from uuid import uuid4

import yaml

from agent.domain.common import SkillRuntime
from agent.utils.exceptions import SkillValidationError
from agent.utils.logger import get_logger

from .schemas import (
    LoadedSkill,
    SkillCallMode,
    SkillManifest,
    SkillMetadata,
    SkillSource,
)

_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_INTERPRETER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class SkillLoader:
    """从内置/用户目录发现 Skill，并以不可变快照方式加载。"""

    def __init__(
        self,
        *,
        builtin_root: Path,
        user_root: Path,
        snapshot_root: Path,
        trust_user_scripts: bool = False,
    ) -> None:
        """固定各目录根路径；用户脚本是否允许执行由配置显式决定。"""
        self.builtin_root = Path(builtin_root).resolve()
        self.user_root = Path(user_root).resolve()
        self.snapshot_root = Path(snapshot_root).resolve()
        self.trust_user_scripts = trust_user_scripts
        self.logger = get_logger("agent.skills.loader")

    def discover(self) -> tuple[SkillMetadata, ...]:
        """扫描内置和用户 Skill 目录，返回基础元数据。"""
        discovered: list[SkillMetadata] = []
        if self.builtin_root.is_dir():
            discovered.extend(
                self._discover_root(
                    self.builtin_root,
                    source=SkillSource.BUILT_IN,
                    scripts_allowed=True,
                )
            )
        if self.user_root.is_dir():
            discovered.extend(
                self._discover_root(
                    self.user_root,
                    source=SkillSource.USER,
                    scripts_allowed=self.trust_user_scripts,
                )
            )
        self.logger.debug(
            "skills_discovered",
            count=len(discovered),
            names=[item.name for item in discovered],
            trust_user_scripts=self.trust_user_scripts,
        )
        return tuple(discovered)

    def load(self, metadata: SkillMetadata) -> LoadedSkill:
        """加载 Skill 并绑定内容 manifest 和快照。

        相同哈希的快照可复用；复用时也必须重新验证，不能仅相信目录存在。
        """
        manifest = _build_manifest(metadata)
        snapshot = (
            self.snapshot_root
            / metadata.name
            / manifest.manifest_hash
        )
        snapshot_reused = snapshot.exists()
        if snapshot.exists():
            _verify_snapshot(snapshot, manifest)
        else:
            self._create_snapshot(metadata.root_path, snapshot, manifest)
        self.logger.debug(
            "skill_loaded",
            skill_id=metadata.name,
            version=metadata.version,
            manifest_hash=manifest.manifest_hash[:16],
            snapshot_reused=snapshot_reused,
            scripts_allowed=metadata.scripts_allowed,
        )
        source_metadata, body = _parse_skill_file(snapshot / "SKILL.md")
        if source_metadata["name"] != metadata.name:
            raise SkillValidationError("快照中的 Skill 名称不一致")
        return LoadedSkill(
            metadata=metadata,
            manifest=manifest,
            snapshot_root=snapshot,
            body=body,
        )

    def verify_script(
        self,
        loaded: LoadedSkill,
        script_relative_path: str,
    ) -> tuple[Path, str]:
        """在执行前验证脚本确实来自不可变快照且哈希未变化。"""
        if not loaded.metadata.scripts_allowed:
            raise SkillValidationError("该 Skill 来源不允许执行脚本")
        path = _safe_relative_path(script_relative_path)
        posix = path.as_posix()
        if not posix.startswith("scripts/"):
            raise SkillValidationError("Skill 脚本必须位于 scripts/ 目录")
        expected_hash = loaded.manifest.files.get(posix)
        if expected_hash is None:
            raise SkillValidationError(f"脚本不在 manifest 中: {posix}")
        target = loaded.snapshot_root.joinpath(*path.parts)
        if target.is_symlink() or not target.is_file():
            raise SkillValidationError(f"脚本不存在或不是普通文件: {posix}")
        actual_hash = _sha256_file(target)
        if actual_hash != expected_hash:
            raise SkillValidationError(f"脚本哈希不匹配: {posix}")
        self.logger.debug(
            "skill_script_verified",
            skill_id=loaded.metadata.name,
            script=posix,
            script_hash=actual_hash[:16],
        )
        return target, actual_hash

    def runtime(self, loaded: LoadedSkill) -> SkillRuntime:
        """提取工具层执行 Skill 脚本所需的运行时摘要。"""
        script_hashes = {
            path: digest
            for path, digest in loaded.manifest.files.items()
            if path.startswith("scripts/")
        }
        return SkillRuntime(
            skill_id=loaded.metadata.name,
            version=loaded.metadata.version,
            manifest_hash=loaded.manifest.manifest_hash,
            snapshot_root=loaded.snapshot_root,
            script_hashes=script_hashes,
            scripts_allowed=loaded.metadata.scripts_allowed,
            call_mode=loaded.metadata.call_mode.value,
            interpreter=loaded.metadata.interpreter,
        )

    def _discover_root(
        self,
        root: Path,
        *,
        source: SkillSource,
        scripts_allowed: bool,
    ) -> list[SkillMetadata]:
        """扫描单个 Skill 根目录；目录名必须与 frontmatter name 一致。"""
        result: list[SkillMetadata] = []
        for child in sorted(root.iterdir(), key=lambda path: path.name):
            if not child.is_dir() or child.is_symlink():
                continue
            skill_file = child / "SKILL.md"
            if not skill_file.is_file() or skill_file.is_symlink():
                continue
            raw, _ = _parse_skill_file(skill_file)
            name = raw["name"]
            if name != child.name:
                raise SkillValidationError(
                    f"Skill 目录名 {child.name!r} 与 name={name!r} 不一致"
                )
            result.append(
                SkillMetadata(
                    name=name,
                    description=raw["description"],
                    version=raw["version"],
                    call_mode=raw["call_mode"],
                    source=source,
                    root_path=child.resolve(),
                    keywords=raw.get("keywords", ()),
                    scripts_allowed=scripts_allowed,
                    interpreter=raw["interpreter"],
                )
            )
        return result

    def _create_snapshot(
        self,
        source_root: Path,
        snapshot: Path,
        manifest: SkillManifest,
    ) -> None:
        """复制文件到临时目录、验证哈希并原子替换为只读快照。"""
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        temp = snapshot.parent / f".tmp-{uuid4().hex}"
        try:
            for relative, expected_hash in manifest.files.items():
                src = source_root.joinpath(*Path(relative).parts)
                dest = temp.joinpath(*Path(relative).parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                if _sha256_file(dest) != expected_hash:
                    raise SkillValidationError("复制快照时内容发生变化")
            _verify_snapshot(temp, manifest)
            for path in sorted(temp.rglob("*"), reverse=True):
                if path.is_file():
                    path.chmod(0o444)
                elif path.is_dir():
                    path.chmod(0o755)
            os.replace(temp, snapshot)
        except Exception:
            if temp.exists():
                shutil.rmtree(temp)
            raise


def _parse_skill_file(path: Path) -> tuple[dict, str]:
    """解析带简单 frontmatter 的 SKILL.md，并严格校验字段类型。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SkillValidationError(f"无法读取 {path}: {exc}") from exc
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillValidationError(f"{path} 缺少 YAML frontmatter")
    try:
        end = next(
            index
            for index in range(1, len(lines))
            if lines[index].strip() == "---"
        )
    except StopIteration as exc:
        raise SkillValidationError(f"{path} frontmatter 未关闭") from exc
    try:
        raw = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as exc:
        raise SkillValidationError(f"{path} frontmatter 解析失败: {exc}") from exc
    if not isinstance(raw, dict):
        raise SkillValidationError(f"{path} frontmatter 必须是对象")

    name = raw.get("name")
    if not isinstance(name, str) or not _SKILL_NAME_RE.fullmatch(name):
        raise SkillValidationError(f"{path} name 非法")
    description = raw.get("description")
    if not isinstance(description, str) or not description.strip():
        raise SkillValidationError(f"{path} description 非法")
    version = raw.get("version")
    if not isinstance(version, str) or not version.strip():
        raise SkillValidationError(f"{path} version 非法")
    try:
        call_mode = SkillCallMode(raw.get("call_mode"))
    except ValueError as exc:
        raise SkillValidationError(f"{path} call_mode 非法") from exc
    keywords_raw = raw.get("keywords", [])
    if not isinstance(keywords_raw, list) or any(
        not isinstance(item, str) or not item.strip()
        for item in keywords_raw
    ):
        raise SkillValidationError(f"{path} keywords 必须是字符串列表")
    interpreter = raw.get("interpreter", "python3")
    if (
        not isinstance(interpreter, str)
        or not _INTERPRETER_RE.fullmatch(interpreter)
    ):
        raise SkillValidationError(f"{path} interpreter 非法")
    return (
        {
            "name": name,
            "description": description.strip(),
            "version": version.strip(),
            "call_mode": call_mode,
            "keywords": tuple(item.strip() for item in keywords_raw),
            "interpreter": interpreter,
        },
        "\n".join(lines[end + 1 :]).strip(),
    )


def _build_manifest(metadata: SkillMetadata) -> SkillManifest:
    """遍历 Skill 文件并生成稳定 manifest；符号链接和特殊文件直接拒绝。"""
    files: dict[str, str] = {}
    root = metadata.root_path
    for current_root, dirs, names in os.walk(root, followlinks=False):
        current = Path(current_root)
        for name in dirs:
            path = current / name
            if path.is_symlink():
                raise SkillValidationError(f"Skill 不允许包含符号链接: {path}")
        dirs[:] = [name for name in dirs if name != "__pycache__"]
        for name in names:
            path = current / name
            if name == ".DS_Store":
                continue
            if path.is_symlink():
                raise SkillValidationError(
                    f"Skill 不允许包含符号链接: {path}"
                )
            if not path.is_file():
                raise SkillValidationError(f"Skill 包含非法文件: {path}")
            relative = path.relative_to(root).as_posix()
            files[relative] = _sha256_file(path)
    canonical = json.dumps(
        {
            "name": metadata.name,
            "version": metadata.version,
            "source": metadata.source.value,
            "files": files,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return SkillManifest(
        skill_id=metadata.name,
        version=metadata.version,
        source=metadata.source,
        manifest_hash=digest,
        files=files,
    )


def _verify_snapshot(snapshot: Path, manifest: SkillManifest) -> None:
    """逐文件验证快照存在且内容哈希与 manifest 一致。"""
    for relative, expected_hash in manifest.files.items():
        target = snapshot.joinpath(*Path(relative).parts)
        if target.is_symlink() or not target.is_file():
            raise SkillValidationError(f"不可变快照缺文件: {relative}")
        if _sha256_file(target) != expected_hash:
            raise SkillValidationError(f"不可变快照哈希不一致: {relative}")


def _safe_relative_path(raw_path: str) -> Path:
    """限制 Skill 脚本必须使用相对路径且不能包含父目录跳转。"""
    if not raw_path or "\x00" in raw_path:
        raise SkillValidationError("脚本路径无效")
    path = Path(raw_path)
    if path.is_absolute() or any(part == ".." for part in path.parts):
        raise SkillValidationError("脚本必须使用 Skill 内相对路径")
    return path


def _sha256_file(path: Path) -> str:
    """流式计算文件 SHA-256，避免大文件一次性读入内存。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
