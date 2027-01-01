"""本地 Gateway 的 JSON-RPC 2.0 消息与领域对象序列化。

Gateway 协议只传 JSON 值，不把 Python 对象、路径对象或 dataclass 直接
交给跨语言前端。所有服务端输出都使用紧凑 UTF-8 JSON，并以换行分隔。
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from agent.core.agent_loop import AgentRunResult
from agent.domain.common import Message
from agent.domain.response import ModelResponse, UsageInfo
from agent.security.types import ApprovalRequest

JSONRPC_VERSION = "2.0"
GATEWAY_PROTOCOL_VERSION = "1.0"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TURN_IN_PROGRESS = -32001
TURN_NOT_FOUND = -32002
APPROVAL_NOT_FOUND = -32003

RpcId = str | int | None
JsonObject = dict[str, Any]


class JsonRpcError(Exception):
    """可在 Gateway 内部抛出并转换成 JSON-RPC error 响应。"""

    def __init__(
        self,
        code: int,
        message: str,
        *,
        data: Any = None,
        request_id: RpcId = None,
    ) -> None:
        """保存标准错误码、说明、可选附加数据和原请求 ID。"""
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        self.request_id = request_id


def result_response(request_id: RpcId, result: Any) -> JsonObject:
    """构造成功的 JSON-RPC response。"""
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "result": result,
    }


def error_response(
    request_id: RpcId,
    code: int,
    message: str,
    *,
    data: Any = None,
) -> JsonObject:
    """构造失败的 JSON-RPC error response。"""
    error: JsonObject = {"code": code, "message": message}
    if data is not None:
        error["data"] = _json_safe(data)
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "error": error,
    }


def notification(method: str, params: Mapping[str, Any] | None = None) -> JsonObject:
    """构造没有 id 的服务端事件 notification。"""
    message: JsonObject = {
        "jsonrpc": JSONRPC_VERSION,
        "method": method,
    }
    if params is not None:
        message["params"] = _json_safe(dict(params))
    return message


def serialize_run_result(result: AgentRunResult) -> JsonObject:
    """把 AgentRunResult 转成跨语言前端可消费的结果对象。"""
    return {
        "conversation_id": result.conversation_id,
        "task_id": result.task_id,
        "iterations": result.iterations,
        "completed": result.completed,
        "notice": result.notice,
        "response": serialize_response(result.response),
    }


def serialize_response(response: ModelResponse) -> JsonObject:
    """序列化模型响应、终止原因、输出状态和 usage。"""
    return {
        "content": response.content,
        "reasoning_content": response.reasoning_content,
        "tool_calls": [
            {
                "id": call.id,
                "name": call.name,
                "arguments": _json_safe(dict(call.arguments)),
            }
            for call in response.tool_calls
        ],
        "finish_reason": response.finish_reason.value,
        "raw_finish_reason": response.raw_finish_reason,
        "content_state": response.content_state.value,
        "reasoning_state": response.reasoning_state.value,
        "tool_calls_state": response.tool_calls_state.value,
        "truncated": response.truncated,
        "usage": _serialize_usage(response.usage),
        "provider_metadata": _json_safe(dict(response.provider_metadata)),
    }


def serialize_message(message: Message) -> JsonObject:
    """序列化一条会话历史消息，不暴露内部仓储字段。"""
    return {
        "role": message.role.value,
        "content": message.content,
        "reasoning_content": message.reasoning_content,
        "tool_calls": [
            {
                "id": call.id,
                "name": call.name,
                "arguments": _json_safe(dict(call.arguments)),
            }
            for call in message.tool_calls
        ],
        "tool_call_id": message.tool_call_id,
        "name": message.name,
        "context_policy": message.context_policy.value,
        "truncated": message.truncated,
        "turn_finish_reason": message.turn_finish_reason,
    }


def serialize_approval_request(request: ApprovalRequest) -> JsonObject:
    """序列化等待前端处理的审批请求。"""
    return {
        "approval_id": request.approval_id,
        "execution_id": request.execution_id,
        "approval_fingerprint": request.approval_fingerprint,
        "status": request.status.value,
        "tool_name": request.tool_name,
        "action": request.action,
        "resource_paths": list(request.resource_paths),
        "argument_summary": request.argument_summary,
        "expires_at": _iso(request.expires_at),
    }


def _serialize_usage(usage: UsageInfo | None) -> JsonObject | None:
    """序列化可选的 Token usage。"""
    if usage is None:
        return None
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
    }


def _json_safe(value: Any) -> Any:
    """递归转换 JSON 兼容值；未知对象转为字符串，避免协议序列化失败。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {
            str(key): _json_safe(child)
            for key, child in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    if is_dataclass(value):
        return _json_safe(asdict(value))
    return str(value)


def _iso(value: datetime | None) -> str | None:
    """把可选 datetime 序列化为 ISO 字符串。"""
    return None if value is None else value.isoformat()
