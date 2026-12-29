from __future__ import annotations

import io
import json
import logging
import sys
import ast
from pathlib import Path

from agent.bootstrap import build_application
from agent.domain.common import ToolCall
from agent.security.audit import InMemoryAuditSink
from agent.security.manager import SecurityManager
from agent.security.policy import SecurityPolicy
from agent.security.resource_guard import ResourceGuard
from agent.storage.memory import InMemoryExecutionRepository
from agent.tools.builtin import register_file_tools
from agent.tools.executor import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.spec import ToolContext
from agent.utils.logger import (
    _EVENT_LABELS,
    configure_logging,
    get_logger,
)


def test_json_logger_adds_context_and_redacts_sensitive_fields() -> None:
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream, force=True)
    try:
        logger = get_logger("agent.test", trace_id="trace-1").bind_context(
            conversation_id="conv-1",
            task_id="task-1",
        )
        assert logger.debug_enabled
        logger.debug("测试调试事件")
        logger.info(
            "configuration_loaded",
            api_key="secret-value",
            access_token="token-value",
            token_count=12,
            max_tokens=128,
            long_value="x" * 3000,
        )
    finally:
        configure_logging("INFO", stream=sys.__stderr__, force=True)

    records = [
        json.loads(line)
        for line in stream.getvalue().splitlines()
        if line.strip()
    ]
    assert [record["event"] for record in records] == [
        "测试调试事件",
        "配置已加载",
    ]
    record = records[-1]
    assert record["level"] == "INFO"
    assert record["logger"] == "agent.test"
    assert record["trace_id"] == "trace-1"
    assert record["conversation_id"] == "conv-1"
    assert record["task_id"] == "task-1"
    assert record["api_key"] == "[REDACTED]"
    assert record["access_token"] == "[REDACTED]"
    assert record["token_count"] == 12
    assert record["max_tokens"] == 128
    assert len(record["long_value"]) < 2100


def test_tool_audit_log_is_correlated_by_trace_and_span(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "note.txt").write_text("hello", encoding="utf-8")
    guard = ResourceGuard((workspace,))
    registry = ToolRegistry()
    register_file_tools(registry)
    executor = ToolExecutor(
        registry=registry,
        security_manager=SecurityManager(
            SecurityPolicy(
                allowed_roots=(workspace,),
                allow_read=True,
            ),
            guard,
        ),
        audit_sink=InMemoryAuditSink(),
        execution_repository=InMemoryExecutionRepository(),
    )
    context = ToolContext(
        workspace_root=workspace,
        resource_guard=guard,
        conversation_id="conv-log",
        task_id="task-log",
        trace_id="trace-log",
    )
    stream = io.StringIO()
    configure_logging("INFO", stream=stream, force=True)
    try:
        result = executor.execute(
            ToolCall(
                id="call-log",
                name="read_file",
                arguments={"path": "note.txt"},
            ),
            context,
        )
    finally:
        configure_logging("INFO", stream=sys.__stderr__, force=True)

    records = [
        json.loads(line)
        for line in stream.getvalue().splitlines()
        if line.strip()
    ]
    completed = next(
        record
        for record in records
        if record["event"] == "执行成功"
    )
    assert completed["execution_id"] == result.execution_id
    assert completed["trace_id"] == "trace-log"
    assert completed["conversation_id"] == "conv-log"
    assert completed["task_id"] == "task-log"
    assert completed["span_id"]


def test_agent_log_level_environment_override(tmp_path) -> None:
    application = build_application(
        env={
            "DEEPSEEK_API_KEY": "test-secret",
            "AGENT_LOG_LEVEL": "DEBUG",
        },
        data_dir=tmp_path / "data",
        client_factory=lambda **_: object(),
    )
    try:
        assert logging.getLogger("agent").level == logging.DEBUG
    finally:
        application.close()
        configure_logging("INFO", stream=sys.__stderr__, force=True)


def test_all_production_log_events_have_chinese_text() -> None:
    missing_events: set[str] = set()
    for path in Path("src/agent").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {"debug", "info", "warning", "error"}
            ):
                if (
                    node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value not in _EVENT_LABELS
                ):
                    missing_events.add(node.args[0].value)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "_audit"
            ):
                for keyword in node.keywords:
                    if (
                        keyword.arg == "event_type"
                        and isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, str)
                        and keyword.value.value not in _EVENT_LABELS
                    ):
                        missing_events.add(keyword.value.value)

    assert not missing_events
