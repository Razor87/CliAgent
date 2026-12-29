from __future__ import annotations

import json
import os
from pathlib import Path

from agent.domain.common import ToolCall
from agent.security.audit import InMemoryAuditSink
from agent.security.manager import SecurityManager
from agent.security.policy import SecurityPolicy
from agent.security.resource_guard import ResourceGuard
from agent.storage.memory import InMemoryExecutionRepository
from agent.tools.builtin import register_search_tools
from agent.tools.executor import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.spec import ToolContext


def _build(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "src").mkdir()
    (workspace / "docs").mkdir()
    (workspace / ".git").mkdir()
    (workspace / "node_modules").mkdir()
    (workspace / "src" / "app.py").write_text(
        "first line\nNeedle api_key=supersecretvalue\nlast\n",
        encoding="utf-8",
    )
    (workspace / "docs" / "readme.md").write_text(
        "lower needle\n",
        encoding="utf-8",
    )
    (workspace / ".git" / "config").write_text(
        "Needle ignored\n",
        encoding="utf-8",
    )
    (workspace / "node_modules" / "pkg.js").write_text(
        "Needle ignored\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside.txt"
    outside.write_text("Needle outside\n", encoding="utf-8")
    os.symlink(outside, workspace / "outside-link.txt")
    os.link(outside, workspace / "outside-hard.txt")

    guard = ResourceGuard((workspace,))
    registry = ToolRegistry()
    register_search_tools(registry)
    executor = ToolExecutor(
        registry=registry,
        security_manager=SecurityManager(
            SecurityPolicy(allowed_roots=(workspace,), allow_read=True),
            guard,
        ),
        audit_sink=InMemoryAuditSink(),
        execution_repository=InMemoryExecutionRepository(),
    )
    return workspace, executor, ToolContext(
        workspace_root=workspace,
        resource_guard=guard,
    )


def test_search_files_finds_case_sensitive_literal_matches(tmp_path) -> None:
    _, executor, context = _build(tmp_path)

    result = executor.execute(
        ToolCall(
            id="search-1",
            name="search_files",
            arguments={"query": "Needle"},
        ),
        context,
    )

    assert result.success
    payload = json.loads(result.content)
    assert [match["path"] for match in payload["matches"]] == [
        "src/app.py"
    ]
    assert payload["matches"][0]["line"] == 2
    assert "supersecretvalue" not in payload["matches"][0]["text"]
    assert "outside" not in payload["matches"][0]["text"]
    assert payload["skipped_entries"] >= 2


def test_search_files_supports_case_insensitive_and_subdirectory(
    tmp_path,
) -> None:
    _, executor, context = _build(tmp_path)

    result = executor.execute(
        ToolCall(
            id="search-2",
            name="search_files",
            arguments={
                "query": "needle",
                "path": "docs",
                "case_sensitive": False,
            },
        ),
        context,
    )

    assert result.success
    payload = json.loads(result.content)
    assert [match["path"] for match in payload["matches"]] == [
        "docs/readme.md"
    ]


def test_search_files_denies_escape_and_multiline_query(tmp_path) -> None:
    _, executor, context = _build(tmp_path)

    escaped = executor.execute(
        ToolCall(
            id="search-3",
            name="search_files",
            arguments={"query": "Needle", "path": ".."},
        ),
        context,
    )
    multiline = executor.execute(
        ToolCall(
            id="search-4",
            name="search_files",
            arguments={"query": "line1\nline2"},
        ),
        context,
    )

    assert not escaped.success
    assert escaped.error_code == "resource_denied"
    assert not multiline.success
    assert multiline.error_code == "execution_failed"
    assert "多行" in multiline.content
