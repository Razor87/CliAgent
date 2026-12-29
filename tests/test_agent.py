from __future__ import annotations

from dataclasses import replace

import pytest

from agent.adapters.base import ModelAdapter
from agent.config.config_loader import DEFAULT_CONFIG_DIR, load_app_config
from agent.context.context_manager import ContextManager
from agent.context.message_selector import select_context_messages
from agent.context.token_counter import TokenCounter
from agent.core.agent_loop import AgentLoop
from agent.core.message_manager import MessageManager
from agent.core.model_retry import ModelRetryPolicy
from agent.domain.common import (
    Capability,
    Message,
    MessageContextPolicy,
    Role,
    StreamDelta,
    ToolCall,
)
from agent.domain.execution import (
    CancellationToken,
    ExecutionStatus,
    TaskBudget,
)
from agent.domain.request import ModelRequest
from agent.domain.model_config import ModelConfig, ModelProtocol
from agent.domain.response import (
    FinishReason,
    ModelCallError,
    ModelCallErrorCategory,
    ModelResponse,
    OutputState,
    UsageInfo,
)
from agent.security.audit import InMemoryAuditSink
from agent.security.manager import SecurityManager
from agent.security.policy import SecurityPolicy
from agent.security.resource_guard import ResourceGuard
from agent.storage.memory import InMemoryExecutionRepository
from agent.tools.builtin import register_file_tools
from agent.tools.executor import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.spec import ToolContext
from agent.utils.exceptions import TaskTimeoutError


class SequenceAdapter(ModelAdapter):
    def __init__(
        self,
        responses: list[ModelResponse | ModelCallError],
    ) -> None:
        self.config = ModelConfig(
            config_id="test",
            provider="test",
            protocol=ModelProtocol.OPENAI_COMPATIBLE,
            model="test",
            api_key_env="TEST_KEY",
        )
        self.responses = responses
        self.requests: list[ModelRequest] = []
        self.timeouts: list[float | None] = []

    @property
    def supported_capabilities(self) -> frozenset[Capability]:
        return frozenset({Capability.TOOL_CALLING, Capability.REASONING})

    def complete(
        self,
        request: ModelRequest,
        *,
        on_delta=None,
        timeout_seconds: float | None = None,
    ) -> ModelResponse:
        self.requests.append(request)
        self.timeouts.append(timeout_seconds)
        response = self.responses.pop(0)
        if isinstance(response, ModelCallError):
            raise response
        if on_delta is not None and response.content:
            on_delta(StreamDelta(content=response.content))
        return response


class DeltaThenErrorAdapter(SequenceAdapter):
    def complete(
        self,
        request: ModelRequest,
        *,
        on_delta=None,
        timeout_seconds: float | None = None,
    ) -> ModelResponse:
        self.requests.append(request)
        self.timeouts.append(timeout_seconds)
        if on_delta is not None:
            on_delta(StreamDelta(content="partial"))
        raise ModelCallError(
            category=ModelCallErrorCategory.SERVER,
            message="stream interrupted",
            retryable=True,
        )


def _response(
    *,
    finish_reason: FinishReason,
    content: str = "",
    tool_calls: tuple[ToolCall, ...] = (),
    tool_calls_state: OutputState = OutputState.ABSENT,
) -> ModelResponse:
    if not content:
        content_state = OutputState.ABSENT
    elif finish_reason in {
        FinishReason.STOP,
        FinishReason.TOOL_CALLS,
    }:
        content_state = OutputState.COMPLETE
    else:
        content_state = OutputState.PARTIAL
    return ModelResponse(
        content=content,
        reasoning_content=None,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        raw_finish_reason=finish_reason.value,
        content_state=content_state,
        reasoning_state=OutputState.ABSENT,
        tool_calls_state=tool_calls_state,
        usage=UsageInfo(10, 2, 12),
    )


def _build(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "note.txt").write_text("hello from tool", encoding="utf-8")
    guard = ResourceGuard((workspace,))
    manager = SecurityManager(
        SecurityPolicy(allowed_roots=(workspace,), allow_read=True),
        guard,
    )
    registry = ToolRegistry()
    register_file_tools(registry)
    audit = InMemoryAuditSink()
    repository = InMemoryExecutionRepository()
    executor = ToolExecutor(
        registry=registry,
        security_manager=manager,
        audit_sink=audit,
        execution_repository=repository,
    )
    context = ToolContext(workspace_root=workspace, resource_guard=guard)
    return executor, context, audit, repository


def test_agent_loop_executes_complete_tool_call_and_returns_final(tmp_path) -> None:
    executor, context, audit, repository = _build(tmp_path)
    call = ToolCall(id="call-1", name="read_file", arguments={"path": "note.txt"})
    adapter = SequenceAdapter(
        [
            _response(
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=(call,),
                tool_calls_state=OutputState.COMPLETE,
            ),
            _response(
                finish_reason=FinishReason.STOP,
                content="The file says hello from tool.",
            ),
        ]
    )

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
    ).run("read note")

    assert result.completed
    assert result.iterations == 2
    assert result.response.content == "The file says hello from tool."
    assert len(adapter.requests) == 2
    assert any(
        message.role is Role.TOOL and "hello from tool" in (message.content or "")
        for message in adapter.requests[1].messages
    )
    assert audit.events[-1].status == ExecutionStatus.SUCCEEDED.value
    assert repository.get(audit.events[-1].execution_id).status is ExecutionStatus.SUCCEEDED


def test_incomplete_tool_call_is_not_executed(tmp_path) -> None:
    executor, context, audit, _ = _build(tmp_path)
    adapter = SequenceAdapter(
        [
            _response(
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=(),
                tool_calls_state=OutputState.PARTIAL,
            )
        ]
    )

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
    ).run("bad call")

    assert not result.completed
    assert result.notice is not None
    assert audit.events == []


def test_agent_loop_shares_trace_and_uses_distinct_tool_spans(tmp_path) -> None:
    executor, context, audit, _ = _build(tmp_path)
    calls = (
        ToolCall(
            id="call-1",
            name="read_file",
            arguments={"path": "note.txt"},
        ),
        ToolCall(
            id="call-2",
            name="read_file",
            arguments={"path": "note.txt"},
        ),
    )
    adapter = SequenceAdapter(
        [
            _response(
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=calls,
                tool_calls_state=OutputState.COMPLETE,
            ),
            _response(
                finish_reason=FinishReason.STOP,
                content="done",
            ),
        ]
    )

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
    ).run("read twice")

    assert result.completed
    assert len({event.trace_id for event in audit.events}) == 1
    assert len({event.span_id for event in audit.events}) == 2


def test_agent_loop_forwards_stream_deltas(tmp_path) -> None:
    executor, context, _, _ = _build(tmp_path)
    adapter = SequenceAdapter(
        [
            _response(
                finish_reason=FinishReason.STOP,
                content="streamed",
            )
        ]
    )
    deltas: list[StreamDelta] = []

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
        on_delta=deltas.append,
    ).run("hi")

    assert result.completed
    assert "".join(delta.content for delta in deltas) == "streamed"


@pytest.mark.parametrize(
    ("finish_reason", "notice_fragment"),
    [
        (FinishReason.CONTEXT_LENGTH_EXCEEDED, "上下文超过模型窗口"),
        (FinishReason.CONTENT_FILTER, "安全策略拦截"),
        (FinishReason.RESOURCE_EXHAUSTED, "资源暂时不足"),
        (FinishReason.CANCELLED_BY_USER, "已停止生成"),
        (FinishReason.ABORTED_UPSTREAM, "上游异常中断"),
        (FinishReason.UNKNOWN, "未识别的结束状态"),
    ],
)
def test_terminal_finish_reason_records_metadata_without_context_pollution(
    tmp_path,
    finish_reason: FinishReason,
    notice_fragment: str,
) -> None:
    executor, context, audit, _ = _build(tmp_path)
    adapter = SequenceAdapter(
        [_response(finish_reason=finish_reason)]
    )
    messages = MessageManager()

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
        message_manager=messages,
    ).run("try once")

    assert not result.completed
    assert result.notice is not None
    assert notice_fragment in result.notice
    assert [message.role for message in messages.messages] == [
        Role.USER,
        Role.ASSISTANT,
    ]
    marker = messages.messages[-1]
    assert marker.content is None
    assert marker.context_policy is MessageContextPolicy.OMIT
    assert marker.turn_finish_reason == finish_reason.value
    assert audit.events == []


def test_length_response_is_persisted_only_for_explicit_continuation(
    tmp_path,
) -> None:
    executor, context, _, _ = _build(tmp_path)
    adapter = SequenceAdapter(
        [
            _response(
                finish_reason=FinishReason.LENGTH,
                content="partial answer",
            )
        ]
    )
    messages = MessageManager()

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
        message_manager=messages,
    ).run("write a long answer")

    assert not result.completed
    assert result.notice is not None
    assert "继续" in result.notice
    partial = messages.messages[-1]
    assert partial.content == "partial answer"
    assert partial.truncated
    assert partial.context_policy is MessageContextPolicy.CONTINUATION_ONLY

    assert select_context_messages(
        (
            *messages.messages,
            Message(role=Role.USER, content="换个问题"),
        )
    ) == (*messages.messages[:1], Message(role=Role.USER, content="换个问题"))
    continued = select_context_messages(
        (
            *messages.messages,
            Message(role=Role.USER, content="继续。"),
        )
    )
    assert len(continued) == 3
    assert continued[1].content == "partial answer"


def test_context_length_exceeded_retries_after_forced_trim(tmp_path) -> None:
    executor, context, _, _ = _build(tmp_path)
    adapter = SequenceAdapter(
        [
            _response(
                finish_reason=FinishReason.CONTEXT_LENGTH_EXCEEDED
            ),
            _response(
                finish_reason=FinishReason.STOP,
                content="trimmed response",
            ),
        ]
    )
    base_model = load_app_config(DEFAULT_CONFIG_DIR).models[
        "deepseek_flash"
    ]
    model = replace(base_model, config_id="test")
    context_manager = ContextManager(
        TokenCounter({"test": model})
    )
    messages = MessageManager(
        initial=(Message(role=Role.USER, content="old context"),)
    )

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
        message_manager=messages,
        context_manager=context_manager,
    ).run("latest request")

    assert result.completed
    assert result.iterations == 1
    assert len(adapter.requests) == 2
    assert len(adapter.requests[0].messages) == 2
    assert [message.content for message in adapter.requests[1].messages] == [
        "latest request"
    ]


def test_rate_limit_is_retried_with_retry_after(tmp_path) -> None:
    executor, context, _, _ = _build(tmp_path)
    adapter = SequenceAdapter(
        [
            ModelCallError(
                category=ModelCallErrorCategory.RATE_LIMIT,
                message="slow down",
                retryable=True,
                retry_after=0.25,
            ),
            _response(
                finish_reason=FinishReason.STOP,
                content="retried",
            ),
        ]
    )
    sleeps: list[float] = []

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
        model_retry=ModelRetryPolicy(max_attempts=2),
        sleep_fn=sleeps.append,
    ).run("hello")

    assert result.completed
    assert result.response.content == "retried"
    assert len(adapter.requests) == 2
    assert sleeps == [0.25]


def test_rate_limit_stops_at_attempt_limit_and_marks_failure(
    tmp_path,
) -> None:
    executor, context, _, _ = _build(tmp_path)
    adapter = SequenceAdapter(
        [
            ModelCallError(
                category=ModelCallErrorCategory.RATE_LIMIT,
                message="slow down",
                retryable=True,
            ),
            ModelCallError(
                category=ModelCallErrorCategory.RATE_LIMIT,
                message="still busy",
                retryable=True,
            ),
        ]
    )
    messages = MessageManager()
    sleeps: list[float] = []

    with pytest.raises(ModelCallError):
        AgentLoop(
            adapter=adapter,
            tool_executor=executor,
            tool_context=context,
            message_manager=messages,
            model_retry=ModelRetryPolicy(
                max_attempts=2,
                base_delay_seconds=0.5,
            ),
            sleep_fn=sleeps.append,
        ).run("hello")

    assert len(adapter.requests) == 2
    assert sleeps == [0.5]
    assert messages.messages[-1].turn_finish_reason == "error:rate_limit"


def test_non_retryable_model_error_persists_omitted_marker(tmp_path) -> None:
    executor, context, audit, _ = _build(tmp_path)
    adapter = SequenceAdapter(
        [
            ModelCallError(
                category=ModelCallErrorCategory.AUTH,
                message="bad key",
                retryable=False,
            )
        ]
    )
    messages = MessageManager()

    with pytest.raises(ModelCallError):
        AgentLoop(
            adapter=adapter,
            tool_executor=executor,
            tool_context=context,
            message_manager=messages,
            model_retry=ModelRetryPolicy(max_attempts=3),
        ).run("hello")

    assert len(adapter.requests) == 1
    marker = messages.messages[-1]
    assert marker.context_policy is MessageContextPolicy.OMIT
    assert marker.turn_finish_reason == "error:auth"
    assert audit.events == []


def test_streamed_partial_output_is_not_retried(tmp_path) -> None:
    executor, context, _, _ = _build(tmp_path)
    adapter = DeltaThenErrorAdapter([])
    sleeps: list[float] = []
    deltas: list[StreamDelta] = []

    with pytest.raises(ModelCallError):
        AgentLoop(
            adapter=adapter,
            tool_executor=executor,
            tool_context=context,
            on_delta=deltas.append,
            model_retry=ModelRetryPolicy(max_attempts=3),
            sleep_fn=sleeps.append,
        ).run("hello")

    assert len(adapter.requests) == 1
    assert len(deltas) == 1
    assert sleeps == []


def test_model_retry_does_not_reexecute_completed_tool_call(tmp_path) -> None:
    executor, context, audit, _ = _build(tmp_path)
    call = ToolCall(
        id="call-1",
        name="read_file",
        arguments={"path": "note.txt"},
    )
    adapter = SequenceAdapter(
        [
            _response(
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=(call,),
                tool_calls_state=OutputState.COMPLETE,
            ),
            ModelCallError(
                category=ModelCallErrorCategory.RATE_LIMIT,
                message="slow down",
                retryable=True,
            ),
            _response(
                finish_reason=FinishReason.STOP,
                content="done",
            ),
        ]
    )

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
        model_retry=ModelRetryPolicy(max_attempts=2),
        sleep_fn=lambda _: None,
    ).run("read then answer")

    assert result.completed
    assert len(adapter.requests) == 3
    assert [event.event_type for event in audit.events] == [
        "execution_authorized",
        "execution_started",
        "execution_succeeded",
    ]


def test_agent_passes_remaining_task_budget_to_adapter(tmp_path) -> None:
    executor, context, _, _ = _build(tmp_path)
    adapter = SequenceAdapter(
        [
            _response(
                finish_reason=FinishReason.STOP,
                content="done",
            )
        ]
    )

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
        task_timeout_seconds=12.0,
        clock=lambda: 5.0,
    ).run("hello")

    assert result.completed
    assert adapter.timeouts == [12.0]


def test_retry_wait_cannot_exceed_task_deadline(tmp_path) -> None:
    executor, context, _, _ = _build(tmp_path)
    adapter = SequenceAdapter(
        [
            ModelCallError(
                category=ModelCallErrorCategory.RATE_LIMIT,
                message="slow down",
                retryable=True,
                retry_after=5.0,
            )
        ]
    )
    sleeps: list[float] = []

    with pytest.raises(TaskTimeoutError):
        AgentLoop(
            adapter=adapter,
            tool_executor=executor,
            tool_context=context,
            model_retry=ModelRetryPolicy(max_attempts=2),
            task_timeout_seconds=1.0,
            clock=lambda: 0.0,
            sleep_fn=sleeps.append,
        ).run("hello")

    assert len(adapter.requests) == 1
    assert sleeps == []


def test_cancelled_task_does_not_call_model(tmp_path) -> None:
    executor, context, _, _ = _build(tmp_path)
    adapter = SequenceAdapter([])
    token = CancellationToken()
    token.cancel()
    context = replace(
        context,
        task_budget=TaskBudget(
            deadline_monotonic=100.0,
            cancellation=token,
        ),
    )

    result = AgentLoop(
        adapter=adapter,
        tool_executor=executor,
        tool_context=context,
    ).run("hello")

    assert adapter.requests == []
    assert not result.completed
    assert result.response.finish_reason is FinishReason.CANCELLED_BY_USER
    assert result.notice == "已停止生成"
    assert result.iterations == 1
