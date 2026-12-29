from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent.domain.common import ToolCall
from agent.sandbox.types import SandboxResult
from agent.security.audit import InMemoryAuditSink
from agent.security.manager import SecurityManager
from agent.security.policy import SecurityPolicy
from agent.security.resource_guard import ResourceGuard
from agent.skills.skill_loader import SkillLoader
from agent.skills.skill_manager import SkillManager
from agent.skills.skill_registry import SkillRegistry
from agent.skills.skill_selector import SkillSelector
from agent.storage.memory import (
    InMemoryExecutionRepository,
    InMemorySkillInvocationRepository,
)
from agent.tools.builtin import register_skill_tools
from agent.tools.executor import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.spec import ToolContext
from agent.utils.exceptions import (
    SkillConflictError,
    SkillValidationError,
)


def _write_skill(
    root: Path,
    name: str,
    *,
    description: str = "A test skill",
    keywords: tuple[str, ...] = (),
    call_mode: str = "both",
    script: bool = True,
) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    keyword_yaml = "".join(f"  - {item}\n" for item in keywords)
    frontmatter = (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "version: 1.0.0\n"
        f"call_mode: {call_mode}\n"
    )
    if keywords:
        frontmatter += f"keywords:\n{keyword_yaml}"
    frontmatter += "---\n\n# Instructions\n\nUse this skill carefully.\n"
    (skill_dir / "SKILL.md").write_text(frontmatter, encoding="utf-8")
    if script:
        scripts = skill_dir / "scripts"
        scripts.mkdir()
        (scripts / "check.py").write_text(
            "print('checked')\n",
            encoding="utf-8",
        )
    return skill_dir


def test_skill_discovery_snapshot_and_script_verification(tmp_path) -> None:
    builtin = tmp_path / "builtin"
    user = tmp_path / "user"
    builtin.mkdir()
    user.mkdir()
    _write_skill(builtin, "code_review", keywords=("review",))
    _write_skill(user, "local_skill", script=False)

    loader = SkillLoader(
        builtin_root=builtin,
        user_root=user,
        snapshot_root=tmp_path / "snapshots",
        trust_user_scripts=False,
    )
    discovered = {skill.name: skill for skill in loader.discover()}

    assert discovered["code_review"].source.value == "builtin"
    assert discovered["code_review"].scripts_allowed is True
    assert discovered["local_skill"].source.value == "user"
    assert discovered["local_skill"].scripts_allowed is False

    loaded = loader.load(discovered["code_review"])
    assert "scripts/check.py" in loaded.manifest.files
    assert (loaded.snapshot_root / "SKILL.md").stat().st_mode & 0o222 == 0
    script, digest = loader.verify_script(loaded, "scripts/check.py")
    assert script.is_file()
    assert digest == loaded.manifest.files["scripts/check.py"]

    source_script = builtin / "code_review" / "scripts" / "check.py"
    source_script.write_text("print('changed')\n", encoding="utf-8")
    reloaded = loader.load(discovered["code_review"])
    assert reloaded.manifest.manifest_hash != loaded.manifest.manifest_hash
    assert (
        loader.verify_script(loaded, "scripts/check.py")[0].read_text(
            encoding="utf-8"
        )
        == "print('checked')\n"
    )


def test_skill_symlink_is_rejected(tmp_path) -> None:
    builtin = tmp_path / "builtin"
    skill_dir = _write_skill(builtin, "unsafe", script=False)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    os.symlink(outside, skill_dir / "linked.txt")
    loader = SkillLoader(
        builtin_root=builtin,
        user_root=tmp_path / "user",
        snapshot_root=tmp_path / "snapshots",
    )
    metadata = loader.discover()[0]
    with pytest.raises(SkillValidationError, match="符号链接"):
        loader.load(metadata)


def test_skill_registry_conflict_and_selector(tmp_path) -> None:
    builtin = tmp_path / "builtin"
    _write_skill(
        builtin,
        "security_review",
        description="Security audit and review",
        keywords=("security", "代码审查"),
    )
    loader = SkillLoader(
        builtin_root=builtin,
        user_root=tmp_path / "user",
        snapshot_root=tmp_path / "snapshots",
    )
    metadata = loader.discover()
    registry = SkillRegistry()
    for item in metadata:
        registry.register(item)
    with pytest.raises(SkillConflictError):
        registry.register(metadata[0])

    selector = SkillSelector(max_selected=2)
    selected = selector.select(registry, "请做一次 security review")
    assert [skill.name for skill in selected] == ["security_review"]
    manual = selector.select(
        registry,
        "unrelated",
        manual_names=("security_review",),
    )
    assert manual[0].name == "security_review"


class FakeSandboxRunner:
    def __init__(self) -> None:
        self.command = None

    def run(
        self,
        command,
        *,
        ceiling,
        execution_id,
        labels=None,
        remaining_timeout_seconds=None,
    ):
        self.command = command
        return SandboxResult(
            sandbox_id="container-1",
            exit_code=0,
            stdout="checked\n",
            stderr="",
            timed_out=False,
            output_truncated=False,
            duration_ms=1,
        )


def test_run_skill_script_uses_snapshot_mount_and_sandbox(tmp_path) -> None:
    builtin = tmp_path / "builtin"
    _write_skill(builtin, "code_review")
    loader = SkillLoader(
        builtin_root=builtin,
        user_root=tmp_path / "user",
        snapshot_root=tmp_path / "snapshots",
    )
    loaded = loader.load(loader.discover()[0])
    runtime = loader.runtime(loaded)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    guard = ResourceGuard((workspace,))
    security = SecurityManager(
        SecurityPolicy(
            allowed_roots=(workspace,),
            allow_command=True,
            require_command_approval=False,
        ),
        guard,
    )
    registry = ToolRegistry()
    register_skill_tools(registry)
    runner = FakeSandboxRunner()
    invocations = InMemorySkillInvocationRepository()
    executor = ToolExecutor(
        registry=registry,
        security_manager=security,
        audit_sink=InMemoryAuditSink(),
        execution_repository=InMemoryExecutionRepository(),
        sandbox_runner=runner,
        skill_invocation_repository=invocations,
    )
    context = ToolContext(
        workspace_root=workspace,
        resource_guard=guard,
        task_id="task-1",
        skill_snapshots={"code_review": runtime},
    )

    result = executor.execute(
        ToolCall(
            id="call-1",
            name="run_skill_script",
            arguments={
                "skill_id": "code_review",
                "script": "scripts/check.py",
                "args": ["--strict"],
            },
        ),
        context,
    )

    assert result.success
    assert runner.command is not None
    assert runner.command.command == (
        "python3",
        "-B",
        "/skills/code_review/scripts/check.py",
        "--strict",
    )
    assert len(runner.command.mounts) == 1
    mount = runner.command.mounts[0]
    assert mount.target == "/skills/code_review"
    assert mount.readonly is True
    assert Path(mount.source).is_dir()
    recorded = invocations.list_by_execution(result.execution_id)
    assert len(recorded) == 1
    assert recorded[0].skill_id == "code_review"
    assert recorded[0].script_path == "scripts/check.py"
    assert recorded[0].status == "succeeded"


def test_skill_manager_injects_skill_into_system_message(tmp_path) -> None:
    builtin = tmp_path / "builtin"
    _write_skill(builtin, "code_review", keywords=("review",))
    loader = SkillLoader(
        builtin_root=builtin,
        user_root=tmp_path / "user",
        snapshot_root=tmp_path / "snapshots",
    )
    manager = SkillManager(
        loader=loader,
        registry=SkillRegistry(),
        selector=SkillSelector(),
    )
    manager.refresh()
    selected = manager.select_for_prompt("please review this")
    loaded = manager.load_selected(selected)
    messages = manager.build_system_messages(loaded)

    assert len(messages) == 1
    assert messages[0].role.value == "system"
    assert "Use this skill carefully" in (messages[0].content or "")
