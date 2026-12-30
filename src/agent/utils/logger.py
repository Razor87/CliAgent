"""结构化 JSON 日志和敏感字段保护。

日志事件名使用稳定英文键，展示文本可映射为中文；字段名保持英文，便于
过滤和自动化分析。格式化前会脱敏敏感键并截断过长字符串，且业务代码
不得把 Prompt、文件内容、Tool 参数值或模型输出正文放进日志字段。
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, TextIO


_SENSITIVE_KEY_PARTS = (
    "api_key",
    "authorization",
    "credential",
    "password",
    "private_key",
    "secret",
)
_MAX_FIELD_CHARS = 2048

_EVENT_LABELS = {
    "agent_iteration_started": "Agent迭代开始",
    "agent_run_cancelled": "Agent运行已取消",
    "agent_run_completed": "Agent运行完成",
    "agent_run_started": "Agent运行开始",
    "application_ready": "应用已就绪",
    "application_starting": "应用启动中",
    "approval_approved": "审批已批准",
    "approval_invalid": "审批无效",
    "approval_requested": "已请求审批",
    "approval_response_received": "已收到审批结果",
    "approval_unavailable": "审批不可用",
    "authorization_allowed": "授权允许",
    "authorization_requested": "已请求授权",
    "chat_input_received": "收到会话输入",
    "chat_output_exit": "会话退出",
    "chat_started": "多轮会话已启动",
    "chat_turn_failed": "会话轮次失败",
    "chat_turn_finished": "会话轮次完成",
    "cli_request_completed": "单次请求完成",
    "cli_request_failed": "单次请求失败",
    "cli_started": "命令行已启动",
    "compose_service_start_requested": "已请求启动Compose服务",
    "compose_service_started": "Compose服务已启动",
    "configuration_loaded": "配置已加载",
    "context_prepared": "上下文已准备",
    "conversation_loaded": "会话历史已加载",
    "database_migrations_applied": "数据库迁移已应用",
    "database_ready": "数据库已就绪",
    "execution_authorized": "执行已授权",
    "execution_cancelled": "执行已取消",
    "execution_denied": "执行已拒绝",
    "execution_failed": "执行失败",
    "execution_marked_unknown": "执行已标记为未知",
    "execution_outcome_unknown": "执行结果未知",
    "execution_recovery_unknown": "恢复执行标记为未知",
    "execution_started": "执行已开始",
    "execution_succeeded": "执行成功",
    "high_risk_pre_execution": "高风险操作执行前审计",
    "isolated_workspace_created": "隔离工作区已创建",
    "managed_proxy_started": "受控代理已启动",
    "model_call_failed": "模型调用失败",
    "model_call_retry": "模型调用重试",
    "model_request_started": "模型请求开始",
    "model_response_received": "已收到模型响应",
    "pre_execution_audit_failed": "执行前审计失败",
    "provider_error_mapped": "供应商错误已映射",
    "provider_request_prepared": "供应商请求已准备",
    "provider_response_normalized": "供应商响应已归一化",
    "provider_stream_normalized": "供应商流式响应已归一化",
    "sandbox_command_completed": "沙箱命令完成",
    "sandbox_command_started": "沙箱命令开始",
    "sandbox_handler_finished": "沙箱处理器完成",
    "sandbox_plan_resolved": "沙箱执行计划已确定",
    "sandbox_run_requested": "已请求沙箱执行",
    "sandbox_runtime_ready": "沙箱运行时已就绪",
    "sandbox_session_created": "沙箱会话已创建",
    "sandbox_session_evicted": "沙箱会话已淘汰",
    "sandbox_session_expired": "沙箱会话已过期",
    "sandbox_session_miss": "沙箱会话未命中",
    "sandbox_session_opened": "沙箱会话已打开",
    "sandbox_session_reuse": "沙箱会话复用",
    "sandbox_session_reused": "沙箱会话已复用",
    "skill_loaded": "Skill已加载",
    "skill_script_verified": "Skill脚本已校验",
    "skills_discovered": "Skills发现完成",
    "skills_ready": "Skills已就绪",
    "skills_selected": "已选择Skills",
    "startup_recovery_checked": "启动恢复已检查",
    "startup_recovery_completed": "启动恢复完成",
    "task_sandbox_cleanup_finished": "任务沙箱清理完成",
    "task_sandbox_cleanup_started": "任务沙箱清理开始",
    "token_usage_recorded": "Token用量已记录",
    "tokenizer_backend_selected": "Tokenizer后端已选择",
    "tool_authorization_decided": "工具授权已决定",
    "tool_call_finished": "工具调用完成",
    "tool_call_started": "工具调用开始",
    "tool_execution_created": "工具执行已创建",
    "tool_handler_started": "工具处理器开始",
    "tool_output_processed": "工具输出已处理",
    "tool_resources_resolved": "工具资源已解析",
    "tool_result_recovered": "工具结果已恢复",
    "tool_result_synthesized": "工具结果已补全",
    "tools_registered": "工具已注册",
    "resource_normalized": "资源路径已规范化",
    "resource_access_checked": "资源访问已检查",
    "resource_hash_computed": "资源内容哈希已计算",
    "resource_write_target_normalized": "写入目标已规范化",
    "resource_parent_directories_started": "开始创建父目录",
    "resource_parent_directories_finished": "父目录创建完成",
    "resource_write_started": "开始写入资源",
    "resource_write_finished": "资源写入完成",
    "resource_delete_started": "开始删除资源",
    "resource_delete_finished": "资源删除完成",
    "resource_file_open_started": "开始打开文件",
    "resource_file_opened": "文件已打开",
    "resource_directory_listed": "目录已列出",
    "context_trim_started": "上下文裁剪开始",
    "context_trim_unchanged": "上下文无需裁剪",
    "context_units_grouped": "上下文原子单元已分组",
    "context_unit_force_dropped": "已强制裁剪上下文单元",
    "context_summary_selected": "已选择上下文摘要",
    "context_trim_finished": "上下文裁剪完成",
    "context_trim_reached_last_unit": "上下文裁剪到达最后一个单元",
    "context_unit_dropped": "已裁剪上下文单元",
    "context_messages_selected": "上下文消息已筛选",
    "context_budget_exceeded": "上下文预算超限",
    "context_budget_final": "上下文预算已确定",
    "approval_auto_rejected": "审批已自动拒绝",
    "approval_prompt_started": "开始等待用户审批",
    "approval_input_closed": "审批输入已关闭",
    "approval_input_received": "已收到审批输入",
    "file_transaction_commit_started": "文件事务提交开始",
    "file_transaction_commit_finished": "文件事务提交完成",
    "file_transaction_rollback_started": "文件事务回滚开始",
    "file_transaction_rollback_finished": "文件事务回滚完成",
    "file_transaction_rollback_failed": "文件事务回滚失败",
    "file_transaction_prepare_started": "文件事务准备开始",
    "file_transaction_prepare_failed": "文件事务准备失败",
    "file_transaction_recovery_skipped": "文件事务恢复已跳过",
    "file_transaction_recovery_started": "文件事务恢复开始",
    "file_transaction_recovered": "文件事务已恢复",
    "file_transaction_recovery_finished": "文件事务恢复完成",
    "built_image_registered": "构建镜像已注册",
    "sandbox_image_resolved": "沙箱镜像已解析",
    "compose_parse_started": "Compose解析开始",
    "compose_parse_finished": "Compose解析完成",
    "compose_start_order_resolved": "Compose启动顺序已确定",
    "skill_manual_selection_started": "开始手动选择Skill",
    "skill_manual_selection_finished": "手动选择Skill完成",
    "skill_auto_selection_finished": "自动选择Skill完成",
    "execution_record_created": "执行记录已创建",
    "execution_state_transitioned": "执行状态已转换",
    "incomplete_executions_loaded": "未完成执行已加载",
    "execution_backend_attached": "执行后端已关联",
    "approval_request_persisted": "审批请求已持久化",
    "approval_status_updated": "审批状态已更新",
    "approval_consume_rejected_expired": "审批消费已拒绝（过期）",
    "approval_consumed": "审批已消费",
    "message_history_initialized": "消息历史已初始化",
    "user_message_added": "用户消息已添加",
    "assistant_message_added": "Assistant消息已添加",
    "tool_result_message_added": "工具结果消息已添加",
}


class JsonLogFormatter(logging.Formatter):
    """把 LogRecord 渲染为单行 JSON。"""

    def format(self, record: logging.LogRecord) -> str:
        """映射中文事件标签，合并结构化字段并序列化为 JSON。"""
        raw_event = getattr(record, "agent_event", record.getMessage())
        event = _EVENT_LABELS.get(raw_event, raw_event)
        fields = getattr(record, "agent_fields", {})
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": event,
        }
        if isinstance(fields, Mapping):
            for key, value in fields.items():
                if value is not None and key != "event":
                    # 统一在输出边界再次脱敏，避免调用方遗漏敏感字段。
                    payload[str(key)] = _safe_value(str(key), value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )


class StructuredLogger:
    """绑定上下文字段的轻量日志适配器。"""

    def __init__(
        self,
        logger: logging.Logger,
        fields: Mapping[str, Any] | None = None,
    ) -> None:
        """包装标准库 Logger，并保存不可变上下文字段副本。"""
        self._logger = logger
        self._fields = dict(fields or {})

    def bind(self, **fields: Any) -> StructuredLogger:
        """返回合并了额外字段的新日志器，不修改原实例。"""
        return StructuredLogger(
            self._logger,
            {**self._fields, **fields},
        )

    @property
    def debug_enabled(self) -> bool:
        """允许调用方在昂贵字段构造前跳过 DEBUG 日志。"""
        return self._logger.isEnabledFor(logging.DEBUG)

    def bind_context(
        self,
        *,
        trace_id: str | None = None,
        span_id: str | None = None,
        conversation_id: str | None = None,
        task_id: str | None = None,
        execution_id: str | None = None,
    ) -> StructuredLogger:
        """绑定 trace/span/conversation/task/execution 关联字段。"""
        return self.bind(
            **{
                key: value
                for key, value in {
                    "trace_id": trace_id,
                    "span_id": span_id,
                    "conversation_id": conversation_id,
                    "task_id": task_id,
                    "execution_id": execution_id,
                }.items()
                if value is not None
            }
        )

    def debug(self, event: str, **fields: Any) -> None:
        """输出 DEBUG 事件。"""
        self._log(logging.DEBUG, event, fields)

    def info(self, event: str, **fields: Any) -> None:
        """输出 INFO 事件。"""
        self._log(logging.INFO, event, fields)

    def warning(self, event: str, **fields: Any) -> None:
        """输出 WARNING 事件。"""
        self._log(logging.WARNING, event, fields)

    def error(
        self,
        event: str,
        *,
        exc_info: bool = False,
        **fields: Any,
    ) -> None:
        """输出 ERROR 事件，可选附带异常堆栈。"""
        self._log(logging.ERROR, event, fields, exc_info=exc_info)

    def _log(
        self,
        level: int,
        event: str,
        fields: Mapping[str, Any],
        *,
        exc_info: bool = False,
    ) -> None:
        """过滤低于阈值的日志，再以 extra 字段交给 Formatter。"""
        if not self._logger.isEnabledFor(level):
            return
        merged = {**self._fields, **fields}
        self._logger.log(
            level,
            event,
            extra={
                "agent_event": event,
                "agent_fields": merged,
            },
            exc_info=exc_info,
        )


def configure_logging(
    level: str,
    *,
    stream: TextIO | None = None,
    force: bool = False,
) -> None:
    """配置 `agent` logger 的 JSON StreamHandler。"""
    normalized = level.upper()
    if normalized not in logging.getLevelNamesMapping():
        raise ValueError(f"未知日志级别: {level}")
    logger = logging.getLogger("agent")
    logger.setLevel(normalized)
    logger.propagate = False
    target_stream = stream or sys.stderr
    if not force:
        for handler in logger.handlers:
            if getattr(handler, "_agent_json_handler", False):
                # 允许测试或 CLI 重复配置流和级别，而不累积重复处理器。
                if isinstance(handler, logging.StreamHandler):
                    handler.setStream(target_stream)
                handler.setLevel(normalized)
                return
    for handler in list(logger.handlers):
        if getattr(handler, "_agent_json_handler", False):
            logger.removeHandler(handler)
            handler.close()
    handler = logging.StreamHandler(target_stream)
    handler.setLevel(normalized)
    handler.setFormatter(JsonLogFormatter())
    handler._agent_json_handler = True  # type: ignore[attr-defined]
    logger.addHandler(handler)


def get_logger(
    name: str = "agent",
    **context: Any,
) -> StructuredLogger:
    """创建带上下文字段的 StructuredLogger。"""
    return StructuredLogger(logging.getLogger(name), context)


def _safe_value(key: str, value: Any) -> Any:
    """递归脱敏敏感键并限制字符串/序列长度。"""
    normalized_key = key.casefold().replace("-", "_")
    if (
        # token 及敏感片段命中时只保留固定占位符，不尝试部分展示。
        normalized_key in {"token", "access_token", "refresh_token", "id_token"}
        or normalized_key.endswith("_token")
        or any(
            part in normalized_key
            for part in _SENSITIVE_KEY_PARTS
        )
    ):
        return "[REDACTED]"
    if isinstance(value, str):
        if len(value) <= _MAX_FIELD_CHARS:
            return value
        return value[:_MAX_FIELD_CHARS] + "...[truncated]"
    if isinstance(value, Mapping):
        return {
            str(child_key): _safe_value(str(child_key), child_value)
            for child_key, child_value in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _safe_value(key, item)
            for item in value[:_MAX_FIELD_CHARS]
        ]
    return value
