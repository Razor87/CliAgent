from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Mapping

from agent.domain.execution import (
    CapabilityDemand,
    ExecutionMode,
    SandboxCommand,
)
from agent.security.resource_guard import ResourceAccessError
from agent.security.types import ActionType, ResourceSet
from agent.tools.registry import ToolRegistry
from agent.tools.spec import (
    ToolContext,
    ToolInvocation,
    ToolRisk,
    ToolSpec,
    sandbox_skill_mounts,
)
from agent.utils.exceptions import SkillValidationError, ToolExecutionError


def _resolve_workspace(
    arguments: Mapping[str, Any], context: ToolContext
) -> ResourceSet:
    resource = context.resource_guard.normalize_relative(
        ".",
        workspace_root=context.workspace_root,
    )
    return ResourceSet((resource,))


def _build_skill_command(invocation: ToolInvocation) -> SandboxCommand:
    skill_id = invocation.arguments["skill_id"]
    script = invocation.arguments["script"]
    raw_args = invocation.arguments.get("args", [])
    assert isinstance(skill_id, str)
    assert isinstance(script, str)
    assert isinstance(raw_args, list)

    runtime = invocation.context.skill_snapshots.get(skill_id)
    if runtime is None:
        raise ToolExecutionError(f"Skill 未在当前任务启用: {skill_id}")
    if not runtime.scripts_allowed:
        raise ToolExecutionError(f"Skill 来源不允许执行脚本: {skill_id}")

    relative = Path(script)
    if (
        relative.is_absolute()
        or any(part == ".." for part in relative.parts)
        or not relative.as_posix().startswith("scripts/")
    ):
        raise ToolExecutionError("脚本路径必须位于 scripts/ 目录")
    relative_posix = relative.as_posix()
    expected_hash = runtime.script_hashes.get(relative_posix)
    if expected_hash is None:
        raise ToolExecutionError(f"脚本未包含在 manifest 中: {relative_posix}")

    snapshot_script = runtime.snapshot_root.joinpath(*relative.parts)
    if snapshot_script.is_symlink() or not snapshot_script.is_file():
        raise ToolExecutionError("Skill 快照脚本不存在")
    if _sha256(snapshot_script) != expected_hash:
        raise ToolExecutionError("Skill 脚本哈希不匹配")

    script_inside_container = f"/skills/{skill_id}/{relative_posix}"
    python_flags = ("-B",) if runtime.interpreter.startswith("python") else ()
    return SandboxCommand(
        command=(
            runtime.interpreter,
            *python_flags,
            script_inside_container,
            *map(str, raw_args),
        ),
        cwd_relative_parts=(),
        workspace_root=str(invocation.context.workspace_root),
        capability_demand=CapabilityDemand(
            requires_temporary_write=True,
            requires_network=False,
        ),
        mounts=sandbox_skill_mounts(invocation.context),
    )


def register_skill_tools(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="run_skill_script",
            description=(
                "Run a validated script from an active Skill inside the task sandbox."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "skill_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 64,
                    },
                    "script": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 1024,
                    },
                    "args": {
                        "type": "array",
                        "maxItems": 64,
                        "items": {
                            "type": "string",
                            "maxLength": 4096,
                        },
                    },
                },
                "required": ["skill_id", "script"],
                "additionalProperties": False,
            },
            action=ActionType.EXECUTE,
            risk=ToolRisk.HIGH,
            execution_mode=ExecutionMode.SANDBOX,
            resource_resolver=_resolve_workspace,
            handler=_build_skill_command,
            idempotent=False,
        )
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
