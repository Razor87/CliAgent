"""本地 JSON-RPC Gateway 的协议和运行时桥接测试。"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from agent.core.agent_loop import AgentRunResult
from agent.domain.common import Message, Role, StreamDelta
from agent.domain.execution import CancellationToken
from agent.domain.response import (
    FinishReason,
    ModelResponse,
    OutputState,
)
from agent.gateway.approvals import GatewayApprovalManager
from agent.gateway.server import GatewaySession
from agent.security.types import (
    ActionType,
    ApprovalRequest,
    ApprovalStatus,
    AuthorizationRequest,
    Resource,
    ResourceSet,
    Subject,
)
from agent.security.approval import build_approval_request


class _MessageSink:
    """线程安全地收集 Gateway 发出的 JSON-RPC 消息。"""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self._condition = threading.Condition()

    def __call__(self, message: dict[str, Any]) -> None:
        """保存消息并唤醒等待中的测试线程。"""
        with self._condition:
            self.messages.append(message)
            self._condition.notify_all()

    def wait_for(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        """等待第一条满足条件的事件，超时则让测试失败。"""
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                for message in self.messages:
                    if predicate(message):
                        return message
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(
                        f"等待 Gateway 消息超时: {self.messages!r}"
                    )
                self._condition.wait(remaining)


class _FakeRuntime:
    """只实现 Gateway 使用的运行时接口。"""

    def __init__(self, *, wait_for_cancel: bool = False) -> None:
        """配置 fake 轮次是正常完成还是等待取消。"""
        self.wait_for_cancel = wait_for_cancel
        self.closed = False

    def model_ids(self) -> tuple[str, ...]:
        """返回固定模型列表。"""
        return ("deepseek_flash",)

    def skill_names(self) -> tuple[str, ...]:
        """返回固定 Skill 列表。"""
        return ("code_review",)

    def new_conversation_id(self) -> str:
        """返回固定会话 ID。"""
        return "conv-gateway"

    def read_messages(self, conversation_id: str) -> tuple[Message, ...]:
        """返回单条历史消息供协议测试。"""
        return (
            Message(role=Role.USER, content=f"history:{conversation_id}"),
        )

    def run_turn(
        self,
        prompt: str,
        *,
        conversation_id: str | None = None,
        model_id: str | None = None,
        requested_skills: tuple[str, ...] = (),
        on_delta=None,
        cancellation: CancellationToken | None = None,
    ) -> AgentRunResult:
        """模拟流式增量、取消和完整终止响应。"""
        if self.wait_for_cancel:
            while not (cancellation and cancellation.is_cancelled()):
                time.sleep(0.005)
            return _run_result(
                conversation_id or "conv-gateway",
                content="",
                finish_reason=FinishReason.CANCELLED_BY_USER,
                completed=False,
                notice="已停止生成",
            )
        if on_delta is not None:
            on_delta(
                StreamDelta(
                    content="gateway ",
                    reasoning_content="think ",
                )
            )
            on_delta(StreamDelta(content="ok"))
        return _run_result(
            conversation_id or "conv-gateway",
            content="gateway ok",
            finish_reason=FinishReason.STOP,
            completed=True,
        )

    def close(self) -> None:
        """记录运行时已被关闭。"""
        self.closed = True


def _run_result(
    conversation_id: str,
    *,
    content: str,
    finish_reason: FinishReason,
    completed: bool,
    notice: str | None = None,
) -> AgentRunResult:
    """构造 Gateway 测试使用的 AgentRunResult。"""
    response = ModelResponse(
        content=content,
        reasoning_content=None,
        tool_calls=(),
        finish_reason=finish_reason,
        raw_finish_reason=finish_reason.value,
        content_state=(
            OutputState.COMPLETE if content else OutputState.ABSENT
        ),
        reasoning_state=OutputState.ABSENT,
        tool_calls_state=OutputState.ABSENT,
        usage=None,
    )
    return AgentRunResult(
        response=response,
        iterations=1,
        completed=completed,
        notice=notice,
        conversation_id=conversation_id,
        task_id="task-gateway",
    )


def test_gateway_ready_ping_and_queries() -> None:
    """握手、ping、模型和 Skill 查询应返回稳定 JSON-RPC 结构。"""
    sink = _MessageSink()
    runtime = _FakeRuntime()
    session = GatewaySession(runtime, sink)
    try:
        session.emit_ready()
        session.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "gateway.ping"}
        )
        session.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "runtime.models"}
        )
        session.handle_message(
            {"jsonrpc": "2.0", "id": 3, "method": "runtime.skills"}
        )
    finally:
        session.close()

    ready = sink.wait_for(
        lambda item: item.get("method") == "gateway.ready"
    )
    assert ready["params"]["models"] == ["deepseek_flash"]
    assert ready["params"]["skills"] == ["code_review"]
    assert _response_for(sink, 1)["result"]["pong"] is True
    assert _response_for(sink, 2)["result"]["models"] == [
        "deepseek_flash"
    ]
    assert _response_for(sink, 3)["result"]["skills"] == [
        "code_review"
    ]


def test_gateway_run_emits_delta_and_completion() -> None:
    """runtime.run 应立即接受请求，并通过 notification 返回流式结果。"""
    sink = _MessageSink()
    runtime = _FakeRuntime()
    session = GatewaySession(runtime, sink)
    try:
        session.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "runtime.run",
                "params": {
                    "prompt": "hello",
                    "conversation_id": "conv-gateway",
                },
            }
        )
        completed = sink.wait_for(
            lambda item: item.get("method") == "turn.completed"
        )
    finally:
        session.close()

    accepted = _response_for(sink, 10)["result"]
    assert accepted["started"] is True
    assert accepted["conversation_id"] == "conv-gateway"
    deltas = [
        item
        for item in sink.messages
        if item.get("method") == "turn.delta"
    ]
    assert "".join(item["params"]["content"] for item in deltas) == "gateway ok"
    assert completed["params"]["result"]["completed"] is True
    assert completed["params"]["result"]["response"]["content"] == "gateway ok"


def test_gateway_cancel_reaches_runtime_token() -> None:
    """runtime.cancel 应取消当前活动轮次并返回完成事件。"""
    sink = _MessageSink()
    runtime = _FakeRuntime(wait_for_cancel=True)
    session = GatewaySession(runtime, sink)
    try:
        session.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "runtime.run",
                "params": {"prompt": "wait"},
            }
        )
        turn_id = _response_for(sink, 20)["result"]["turn_id"]
        session.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "runtime.cancel",
                "params": {"turn_id": turn_id},
            }
        )
        completed = sink.wait_for(
            lambda item: item.get("method") == "turn.completed"
        )
    finally:
        session.close()

    assert _response_for(sink, 21)["result"]["cancelled"] is True
    assert completed["params"]["result"]["completed"] is False
    assert (
        completed["params"]["result"]["response"]["finish_reason"]
        == "cancelled_by_user"
    )


def test_gateway_unknown_method_returns_protocol_error() -> None:
    """未知方法必须返回标准 METHOD_NOT_FOUND，而不是内部错误。"""
    sink = _MessageSink()
    session = GatewaySession(_FakeRuntime(), sink)
    try:
        session.handle_message(
            {"jsonrpc": "2.0", "id": 30, "method": "unknown.method"}
        )
    finally:
        session.close()

    assert _response_for(sink, 30)["error"]["code"] == -32601


def test_gateway_approval_manager_bridges_frontend_decision() -> None:
    """审批请求应等待前端 approval.resolve 后继续执行。"""
    sink = _MessageSink()
    manager = GatewayApprovalManager(
        lambda method, params: sink(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": dict(params),
            }
        )
    )
    request = _approval_request()
    result: list[ApprovalStatus] = []
    worker = threading.Thread(
        target=lambda: result.append(manager.request_approval(request))
    )
    worker.start()
    event = sink.wait_for(
        lambda item: item.get("method") == "approval.request"
    )

    assert manager.resolve(
        event["params"]["approval_id"],
        ApprovalStatus.APPROVED,
    )
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert result == [ApprovalStatus.APPROVED]


def _response_for(
    sink: _MessageSink,
    request_id: int,
) -> dict[str, Any]:
    """按 JSON-RPC id 查找 response。"""
    return sink.wait_for(
        lambda item: item.get("id") == request_id
        and "method" not in item
    )


def _approval_request() -> ApprovalRequest:
    """构造带有效期限的审批请求。"""
    authorization = AuthorizationRequest(
        subject=Subject(subject_id="agent"),
        execution_id="exec-gateway",
        tool_name="run_command",
        action=ActionType.EXECUTE,
        resources=ResourceSet(
            (
                Resource(
                    resource_type="directory",
                    canonical_path="/tmp/workspace",
                    workspace_root="/tmp/workspace",
                    relative_parts=(),
                ),
            )
        ),
        arguments={"command": ["pytest"]},
    )
    return build_approval_request(
        authorization,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
    )
