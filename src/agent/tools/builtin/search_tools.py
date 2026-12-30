"""工作区文本文件的受限字面搜索。

搜索使用有界 BFS，忽略常见依赖/缓存目录和二进制文件，并限制目录数、
文件数、单文件大小和结果长度，防止一次搜索耗尽内存或上下文预算。
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any, Mapping

from agent.domain.execution import ExecutionMode
from agent.security.resource_guard import ResourceAccessError
from agent.security.types import ActionType, Resource, ResourceSet
from agent.tools.registry import ToolRegistry
from agent.tools.spec import (
    ToolContext,
    ToolInvocation,
    ToolRisk,
    ToolSpec,
)
from agent.utils.exceptions import ToolExecutionError


_IGNORED_DIRECTORIES = frozenset(
    {
        ".git",
        ".hg",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".svn",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
    }
)
_MAX_DIRECTORIES = 2000
_MAX_FILES = 5000
_MAX_FILE_BYTES = 512 * 1024
_MAX_LINE_CHARS = 500
_MAX_RESULT_CHARS = 32 * 1024


def _resolve_search_root(
    arguments: Mapping[str, Any],
    context: ToolContext,
) -> ResourceSet:
    """确保搜索根目录在授权工作区内。"""
    path = arguments.get("path", ".")
    assert isinstance(path, str)
    resource = context.resource_guard.normalize_relative(
        path,
        workspace_root=context.workspace_root,
    )
    if resource.resource_type != "directory":
        raise ResourceAccessError("search_files 的 path 必须是授权目录")
    return ResourceSet((resource,))


def _search_files(invocation: ToolInvocation) -> str:
    """执行字面查询并返回匹配行、扫描统计和截断标记。"""
    query = invocation.arguments["query"]
    case_sensitive = invocation.arguments.get("case_sensitive", True)
    max_results = invocation.arguments.get("max_results", 50)
    assert isinstance(query, str)
    assert isinstance(case_sensitive, bool)
    assert isinstance(max_results, int)
    if "\n" in query or "\r" in query:
        raise ToolExecutionError("search_files.query 不支持多行搜索")

    guard = invocation.context.resource_guard
    root = invocation.resources.resources[0]
    queue: deque[Resource] = deque([root])
    matches: list[dict[str, Any]] = []
    directories_visited = 0
    files_visited = 0
    skipped_entries = 0
    scan_limited = False
    output_chars = 0
    needle = query if case_sensitive else query.casefold()

    while queue:
        directory = queue.popleft()
        directories_visited += 1
        if directories_visited > _MAX_DIRECTORIES:
            scan_limited = True
            break
        try:
            entries = guard.list_directory(directory)
        except (OSError, ResourceAccessError):
            skipped_entries += 1
            continue
        for entry in entries:
            name = entry["name"]
            kind = entry["type"]
            child_parts = (*directory.relative_parts, name)
            child_path = "/".join(child_parts)
            if kind == "directory":
                if name in _IGNORED_DIRECTORIES:
                    continue
                try:
                    child = guard.normalize_relative(
                        child_path,
                        workspace_root=invocation.context.workspace_root,
                    )
                except ResourceAccessError:
                    skipped_entries += 1
                    continue
                queue.append(child)
                continue
            if kind != "file":
                skipped_entries += 1
                continue
            files_visited += 1
            if files_visited > _MAX_FILES:
                scan_limited = True
                queue.clear()
                break
            try:
                child = guard.normalize_relative(
                    child_path,
                    workspace_root=invocation.context.workspace_root,
                )
                with guard.open_regular_file(child) as stream:
                    raw = stream.read(_MAX_FILE_BYTES + 1)
            except (OSError, ResourceAccessError):
                skipped_entries += 1
                continue
            if len(raw) > _MAX_FILE_BYTES:
                raw = raw[:_MAX_FILE_BYTES]
                scan_limited = True
            if b"\x00" in raw[:4096]:
                # 前 4KiB 含 NUL 视为二进制，避免把大文件当文本搜索。
                skipped_entries += 1
                continue
            text = raw.decode("utf-8", errors="replace")
            for line_number, line in enumerate(text.splitlines(), start=1):
                haystack = line if case_sensitive else line.casefold()
                if needle not in haystack:
                    continue
                snippet = _snippet(
                    line,
                    query,
                    case_sensitive=case_sensitive,
                )
                item = {
                    "path": child_path,
                    "line": line_number,
                    "text": snippet,
                }
                matches.append(item)
                output_chars += len(child_path) + len(snippet) + 32
                if (
                    len(matches) >= max_results
                    or output_chars >= _MAX_RESULT_CHARS
                ):
                    scan_limited = True
                    break
            if scan_limited and (
                len(matches) >= max_results
                or output_chars >= _MAX_RESULT_CHARS
            ):
                break
        if scan_limited and (
            len(matches) >= max_results
            or output_chars >= _MAX_RESULT_CHARS
        ):
            break

    return json.dumps(
        {
            "matches": matches,
            "truncated": scan_limited,
            "scanned_files": files_visited,
            "skipped_entries": skipped_entries,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _snippet(
    line: str,
    query: str,
    *,
    case_sensitive: bool,
) -> str:
    """截取命中行附近片段，保证结果有界且保留查询位置。"""
    stripped = line.strip()
    if len(stripped) <= _MAX_LINE_CHARS:
        return stripped
    haystack = stripped if case_sensitive else stripped.casefold()
    needle = query if case_sensitive else query.casefold()
    match_at = haystack.find(needle)
    if match_at < 0:
        return stripped[:_MAX_LINE_CHARS] + "...[line truncated]"
    start = max(0, match_at - _MAX_LINE_CHARS // 3)
    end = min(len(stripped), start + _MAX_LINE_CHARS)
    snippet = stripped[start:end]
    if start > 0:
        snippet = "...[line prefix omitted]" + snippet
    if end < len(stripped):
        snippet += "...[line truncated]"
    return snippet


def register_search_tools(registry: ToolRegistry) -> None:
    """注册只读 search_files 工具。"""
    registry.register(
        ToolSpec(
            name="search_files",
            description=(
                "Search UTF-8 text files under an authorized workspace "
                "directory using a literal query."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 256,
                    },
                    "path": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 1024,
                    },
                    "case_sensitive": {"type": "boolean"},
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            action=ActionType.READ,
            risk=ToolRisk.MEDIUM,
            execution_mode=ExecutionMode.LOCAL,
            resource_resolver=_resolve_search_root,
            handler=_search_files,
            idempotent=True,
        )
    )
