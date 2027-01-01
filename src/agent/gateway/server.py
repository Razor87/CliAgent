"""本地 Gateway 的 JSON-RPC 消息分发和运行时桥接。

本模块把前端请求转换为 `AgentRuntime` 调用，并把流式增量、完成结果、
错误和审批请求转成 JSON-RPC 事件。它不依赖 stdin/stdout，具体传输由
`stdio.py` 或未来的 Socket/WebSocket 层注入。
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import uuid4

from agent.adapters.base import DeltaCallback
from agent.core.agent_loop import AgentRunResult
from agent.domain.common import Message
from agent.domain.execution import CancellationToken
from agent.domain.response import ModelCallError
from agent.security.output_guard import OutputGuard
from agent.security.types import ApprovalStatus

from .approvals import GatewayApprovalManager
from .protocol import (
    APPROVAL_NOT_FOUND,
    GATEWAY_PROTOCOL_VERSION,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    JSONRPC_VERSION,
    METHOD_NOT_FOUND,
    TURN_IN_PROGRESS,
    TURN_NOT_FOUND,
    JsonObject,
    RpcId,
    error_response,
    notification,
    result_response,
    serialize_message,
    serialize_run_result,
)

MessageSender = Callable[[JsonObject], None]


class RuntimeApi(Protocol):
    """Gateway 所需的共享运行时最小接口。"""

    def model_ids(self) -> tuple[str, ...]:
        """返回可用模型 ID。"""
        ...

    def skill_names(self) -> tuple[str, ...]:
        """返回可用 Skill 名称。"""
        ...

    def new_conversation_id(self) -> str:
        """创建新的会话 ID。"""
        ...

    def read_messages(self, conversation_id: str) -> tuple[Message, ...]:
        """读取会话历史。"""
        ...

    def run_turn(
        self,
        prompt: str,
        *,
        conversation_id: str | None = None,
        model_id: str | None = None,
        requested_skills: tuple[str, ...] = (),
        on_delta: DeltaCallback | None = None,
        cancellation: CancellationToken | None = None,
    ) -> AgentRunResult:
        """执行一轮 Agent 交互。"""
        ...

    def close(self) -> None:
        """关闭运行时资源。"""
        ...


@dataclass(frozen=True, slots=True)
class _ActiveTurn:
    """当前 Gateway 中唯一活动轮次的状态。"""

    turn_id: str
    conversation_id: str
    cancellation: CancellationToken


class GatewaySession:
    """无传输依赖的 Gateway 会话处理器。

    `send` 回调必须线程安全，因为 JSON-RPC response 可能由运行线程发出。
    Gateway 默认串行执行运行时轮次：同一时刻只允许一个活动 turn，避免
    多个前端请求交错修改同一运行时和会话状态。
    """

    def __init__(
        self,
        runtime: RuntimeApi,
        send: MessageSender,
        *,
        approval_manager: GatewayApprovalManager | None = None,
    ) -> None:
        """保存运行时、输出回调和可选前端审批器。"""
        self._runtime = runtime
        self._send = send
        self._approval_manager = approval_manager
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="razor-gateway",
        )
        self._state_lock = threading.Lock()
        self._active_turn: _ActiveTurn | None = None
        self._shutdown_event = threading.Event()
        self._closed = False
        self._output_guard = OutputGuard(max_chars=4_000)

    @property
    def shutdown_requested(self) -> bool:
        """前端是否已请求正常关闭 Gateway。"""
        return self._shutdown_event.is_set()

    @property
    def has_active_turn(self) -> bool:
        """当前是否存在尚未完成的运行时轮次。"""
        with self._state_lock:
            return self._active_turn is not None

    def emit_ready(self) -> None:
        """发送第一条 `gateway.ready` 握手事件。"""
        self._send(
            notification(
                "gateway.ready",
                {
                    "protocol_version": GATEWAY_PROTOCOL_VERSION,
                    "pid": os.getpid(),
                    "models": list(self._runtime.model_ids()),
                    "skills": list(self._runtime.skill_names()),
                },
            )
        )

    def handle_message(self, message: Any) -> None:
        """处理一条来自前端的 JSON-RPC 请求或通知。"""
        if not isinstance(message, Mapping):
            self._send(
                error_response(
                    None,
                    INVALID_REQUEST,
                    "JSON-RPC 消息必须是对象",
                )
            )
            return
        request_id = message.get("id")
        has_id = "id" in message
        method = message.get("method")
        if (
            message.get("jsonrpc") != JSONRPC_VERSION
            or not isinstance(method, str)
            or not method
        ):
            self._send(
                error_response(
                    request_id if has_id else None,
                    INVALID_REQUEST,
                    "JSON-RPC 版本或 method 非法",
                )
            )
            return

        raw_params = message.get("params", {})
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, Mapping):
            params = dict(raw_params)
        else:
            if has_id:
                self._send(
                    error_response(
                        request_id,
                        INVALID_PARAMS,
                        "params 必须是对象",
                    )
                )
            return

        if method == "runtime.run":
            try:
                self._handle_run(params, request_id, has_id)
            except ValueError as exc:
                if has_id:
                    self._send(
                        error_response(
                            request_id,
                            INVALID_PARAMS,
                            str(exc),
                        )
                    )
            return
        try:
            result = self._dispatch(method, params)
        except ValueError as exc:
            if has_id:
                self._send(
                    error_response(
                        request_id,
                        INVALID_PARAMS,
                        str(exc),
                    )
                )
            return
        except KeyError as exc:
            if has_id:
                self._send(
                    error_response(
                        request_id,
                        METHOD_NOT_FOUND,
                        f"未知方法: {exc.args[0]}",
                    )
                )
            return
        except Exception as exc:
            if has_id:
                self._send(
                    error_response(
                        request_id,
                        INTERNAL_ERROR,
                        "Gateway 内部错误",
                        data=self._serialize_exception(exc),
                    )
                )
            return
        if has_id:
            self._send(result_response(request_id, result))

    def close(self) -> None:
        """停止接收新请求、取消活动轮次并释放运行时资源。"""
        if self._closed:
            return
        self._closed = True
        self._shutdown_event.set()
        with self._state_lock:
            active = self._active_turn
        if active is not None:
            active.cancellation.cancel()
        if self._approval_manager is not None:
            self._approval_manager.reject_all()
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._runtime.close()

    def __enter__(self) -> "GatewaySession":
        """支持 with 管理 Gateway 生命周期。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时关闭 Gateway。"""
        self.close()

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        """处理方法表，并将参数错误留给外层转换为 JSON-RPC error。"""
        if method == "gateway.ping":
            return {
                "pong": True,
                "protocol_version": GATEWAY_PROTOCOL_VERSION,
            }
        if method == "gateway.shutdown":
            self._shutdown_event.set()
            return {"shutdown": True}
        if method == "runtime.models":
            return {"models": list(self._runtime.model_ids())}
        if method == "runtime.skills":
            return {"skills": list(self._runtime.skill_names())}
        if method == "runtime.messages":
            conversation_id = _required_string(params, "conversation_id")
            return {
                "messages": [
                    serialize_message(message)
                    for message in self._runtime.read_messages(
                        conversation_id
                    )
                ]
            }
        if method == "runtime.cancel":
            return self._handle_cancel(params)
        if method == "approval.resolve":
            return self._handle_approval_resolve(params)
        raise KeyError(method)

    def _handle_run(
        self,
        params: dict[str, Any],
        request_id: RpcId,
        has_id: bool,
    ) -> None:
        """验证 run 参数并立即返回已接受状态，实际轮次在线程池执行。"""
        prompt = _required_string(params, "prompt")
        conversation_id = _optional_string(params, "conversation_id")
        model_id = _optional_string(params, "model_id")
        requested_skills = _string_list(params.get("requested_skills", []))
        streaming = params.get("streaming", True)
        if not isinstance(streaming, bool):
            raise ValueError("streaming 必须是布尔值")

        active = _ActiveTurn(
            turn_id=str(uuid4()),
            conversation_id=(
                conversation_id or self._runtime.new_conversation_id()
            ),
            cancellation=CancellationToken(),
        )
        with self._state_lock:
            if self._active_turn is not None:
                if has_id:
                    self._send(
                        error_response(
                            request_id,
                            TURN_IN_PROGRESS,
                            "已有运行中的 turn",
                        )
                    )
                return
            self._active_turn = active

        accepted = {
            "turn_id": active.turn_id,
            "conversation_id": active.conversation_id,
            "started": True,
        }
        if has_id:
            self._send(result_response(request_id, accepted))
        else:
            self._send(notification("turn.accepted", accepted))

        try:
            self._executor.submit(
                self._run_turn,
                active,
                prompt=prompt,
                model_id=model_id,
                requested_skills=tuple(requested_skills),
                streaming=streaming,
            )
        except Exception as exc:
            self._clear_active(active)
            self._send(
                notification(
                    "turn.failed",
                    {
                        "turn_id": active.turn_id,
                        "conversation_id": active.conversation_id,
                        "error": self._serialize_exception(exc),
                    },
                )
            )

    def _run_turn(
        self,
        active: _ActiveTurn,
        *,
        prompt: str,
        model_id: str | None,
        requested_skills: tuple[str, ...],
        streaming: bool,
    ) -> None:
        """在运行线程中执行一轮，并发送增量、完成或失败事件。"""

        def on_delta(delta) -> None:
            """把运行时流式片段转换为 `turn.delta` notification。"""
            self._send(
                notification(
                    "turn.delta",
                    {
                        "turn_id": active.turn_id,
                        "conversation_id": active.conversation_id,
                        "content": delta.content,
                        "reasoning_content": delta.reasoning_content,
                    },
                )
            )

        try:
            result = self._runtime.run_turn(
                prompt,
                conversation_id=active.conversation_id,
                model_id=model_id,
                requested_skills=requested_skills,
                on_delta=on_delta if streaming else None,
                cancellation=active.cancellation,
            )
        except Exception as exc:
            self._send(
                notification(
                    "turn.failed",
                    {
                        "turn_id": active.turn_id,
                        "conversation_id": active.conversation_id,
                        "error": self._serialize_exception(exc),
                    },
                )
            )
        else:
            self._send(
                notification(
                    "turn.completed",
                    {
                        "turn_id": active.turn_id,
                        "conversation_id": active.conversation_id,
                        "result": serialize_run_result(result),
                    },
                )
            )
        finally:
            self._clear_active(active)

    def _handle_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        """按 turn_id 或 conversation_id 取消当前活动轮次。"""
        turn_id = _optional_string(params, "turn_id")
        conversation_id = _optional_string(params, "conversation_id")
        if turn_id is None and conversation_id is None:
            raise ValueError("必须提供 turn_id 或 conversation_id")
        with self._state_lock:
            active = self._active_turn
        if active is None or (
            turn_id is not None
            and active.turn_id != turn_id
        ) or (
            conversation_id is not None
            and active.conversation_id != conversation_id
        ):
            return {
                "cancelled": False,
                "error_code": TURN_NOT_FOUND,
            }
        active.cancellation.cancel()
        return {
            "cancelled": True,
            "turn_id": active.turn_id,
            "conversation_id": active.conversation_id,
        }

    def _handle_approval_resolve(
        self,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """接收前端对 `approval.request` 的批准、拒绝或过期决定。"""
        approval_id = _required_string(params, "approval_id")
        decision = _required_string(params, "decision").lower()
        mapping = {
            "approved": ApprovalStatus.APPROVED,
            "rejected": ApprovalStatus.REJECTED,
            "expired": ApprovalStatus.EXPIRED,
        }
        status = mapping.get(decision)
        if status is None:
            raise ValueError(
                "decision 必须是 approved、rejected 或 expired"
            )
        if self._approval_manager is None:
            raise ValueError("当前 Gateway 未配置审批器")
        resolved = self._approval_manager.resolve(approval_id, status)
        if not resolved:
            raise ValueError(f"审批不存在或已完成: {approval_id}")
        return {"resolved": True, "approval_id": approval_id}

    def _serialize_exception(self, exc: Exception) -> JsonObject:
        """生成脱敏后的错误数据，避免将敏感文本直接暴露给前端。"""
        data: JsonObject = {
            "type": type(exc).__name__,
            "message": self._output_guard.sanitize(str(exc)),
        }
        if isinstance(exc, ModelCallError):
            data.update(
                {
                    "category": exc.category.value,
                    "retryable": exc.retryable,
                    "raw_error_code": exc.raw_error_code,
                }
            )
        return data

    def _clear_active(self, active: _ActiveTurn) -> None:
        """仅清除与当前 turn 匹配的活动状态，避免竞态误删。"""
        with self._state_lock:
            if self._active_turn is active:
                self._active_turn = None


def _required_string(params: Mapping[str, Any], key: str) -> str:
    """读取必填非空字符串参数。"""
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 必须是非空字符串")
    return value


def _optional_string(
    params: Mapping[str, Any],
    key: str,
) -> str | None:
    """读取可省略字符串参数。"""
    value = params.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 必须是非空字符串")
    return value


def _string_list(value: Any) -> list[str]:
    """校验字符串数组参数。"""
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip()
        for item in value
    ):
        raise ValueError("requested_skills 必须是字符串数组")
    return list(value)
