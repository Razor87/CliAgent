from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from agent.adapters.openai_compatible import OpenAICompatibleAdapter
from agent.config.config_loader import DEFAULT_CONFIG_DIR, load_app_config
from agent.domain.common import Message, Role, ToolDefinition
from agent.domain.request import ModelRequest
from agent.domain.response import (
    FinishReason,
    ModelCallError,
    ModelCallErrorCategory,
    OutputState,
)


class FakeCompletions:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(
            id="response-1",
            model=kwargs["model"],
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(
                        content="hello",
                        reasoning_content="thinking",
                        tool_calls=None,
                        refusal=None,
                    ),
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=2,
                total_tokens=12,
            ),
        )


class FakeClient:
    def __init__(self, response: Any = None) -> None:
        self.chat = SimpleNamespace(
            completions=FakeCompletions()
        )
        if response is not None:
            self.chat.completions.create = lambda **_: response  # type: ignore[method-assign]


def _config():
    config = load_app_config(DEFAULT_CONFIG_DIR).models["deepseek_flash"]
    return config


def test_openai_adapter_normalizes_basic_response() -> None:
    client = FakeClient()
    adapter = OpenAICompatibleAdapter(_config(), client)

    result = adapter.complete(
        ModelRequest(
            messages=(Message(role=Role.USER, content="hi"),),
        ),
        timeout_seconds=5.0,
    )

    assert result.finish_reason is FinishReason.STOP
    assert result.raw_finish_reason == "stop"
    assert result.content == "hello"
    assert result.reasoning_content == "thinking"
    assert result.content_state is OutputState.COMPLETE
    assert result.reasoning_state is OutputState.COMPLETE
    assert result.tool_calls_state is OutputState.ABSENT
    assert result.usage is not None
    assert result.usage.prompt_tokens == 10
    assert not result.truncated
    assert client.chat.completions.calls[0]["max_tokens"] == 8192
    assert client.chat.completions.calls[0]["timeout"] == 5.0


def test_request_timeout_never_exceeds_model_configuration() -> None:
    client = FakeClient()
    adapter = OpenAICompatibleAdapter(_config(), client)

    adapter.complete(
        ModelRequest(
            messages=(Message(role=Role.USER, content="hi"),),
        ),
        timeout_seconds=999.0,
    )

    assert client.chat.completions.calls[0]["timeout"] == 120.0


def test_resource_exhaustion_and_aborted_are_distinct() -> None:
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="insufficient_system_resource",
                message=SimpleNamespace(
                    content="partial",
                    reasoning_content=None,
                    tool_calls=None,
                ),
            )
        ],
        usage=None,
    )
    adapter = OpenAICompatibleAdapter(_config(), FakeClient(response))
    result = adapter.complete(
        ModelRequest(messages=(Message(role=Role.USER, content="hi"),))
    )
    assert result.finish_reason is FinishReason.RESOURCE_EXHAUSTED
    assert result.content_state is OutputState.PARTIAL

    response.choices[0].finish_reason = "aborted"
    result = adapter.complete(
        ModelRequest(messages=(Message(role=Role.USER, content="hi"),))
    )
    assert result.finish_reason is FinishReason.ABORTED_UPSTREAM


def test_complete_tool_calls_are_normalized() -> None:
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="tool_calls",
                message=SimpleNamespace(
                    content=None,
                    reasoning_content=None,
                    tool_calls=[
                        SimpleNamespace(
                            id="call-1",
                            function=SimpleNamespace(
                                name="get_weather",
                                arguments='{"location":"Beijing"}',
                            ),
                        )
                    ],
                ),
            )
        ],
        usage=None,
    )
    adapter = OpenAICompatibleAdapter(_config(), FakeClient(response))
    result = adapter.complete(
        ModelRequest(messages=(Message(role=Role.USER, content="weather"),))
    )

    assert result.finish_reason is FinishReason.TOOL_CALLS
    assert result.tool_calls_state is OutputState.COMPLETE
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].arguments == {"location": "Beijing"}


def test_invalid_tool_arguments_are_not_executable() -> None:
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="tool_calls",
                message=SimpleNamespace(
                    content=None,
                    reasoning_content=None,
                    tool_calls=[
                        SimpleNamespace(
                            id="call-1",
                            function=SimpleNamespace(
                                name="get_weather",
                                arguments='{"location":',
                            ),
                        )
                    ],
                ),
            )
        ],
        usage=None,
    )
    adapter = OpenAICompatibleAdapter(_config(), FakeClient(response))
    result = adapter.complete(
        ModelRequest(messages=(Message(role=Role.USER, content="weather"),))
    )

    assert result.tool_calls == ()
    assert result.tool_calls_state is OutputState.PARTIAL
    assert "tool_call_errors" in result.provider_metadata


def test_reasoning_replay_and_thinking_parameter() -> None:
    client = FakeClient()
    adapter = OpenAICompatibleAdapter(_config(), client)
    tool = ToolDefinition(
        name="get_weather",
        description="Weather",
        parameters={"type": "object"},
    )
    messages = (
        Message(role=Role.USER, content="question"),
        Message(
            role=Role.ASSISTANT,
            content="answer",
            reasoning_content="must be replayed",
        ),
    )

    adapter.complete(
        ModelRequest(
            messages=messages,
            tools=(tool,),
            reasoning_enabled=False,
        )
    )
    payload = client.chat.completions.calls[0]
    assert payload["messages"][1]["reasoning_content"] == "must be replayed"
    assert payload["extra_body"]["thinking"] == {"type": "disabled"}

    adapter.complete(ModelRequest(messages=messages))
    payload = client.chat.completions.calls[1]
    assert "reasoning_content" not in payload["messages"][1]


def _stream_chunk(
    *,
    content: str | None = None,
    reasoning_content: str | None = None,
    tool_calls: list[Any] | None = None,
    finish_reason: str | None = None,
    usage: Any = None,
):
    return SimpleNamespace(
        id="stream-1",
        model="deepseek-flash",
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=content,
                    reasoning_content=reasoning_content,
                    tool_calls=tool_calls,
                ),
                finish_reason=finish_reason,
            )
        ]
        if finish_reason != "__usage_only__"
        else [],
        usage=usage,
    )


def test_streaming_accumulates_content_reasoning_and_usage() -> None:
    chunks = [
        _stream_chunk(reasoning_content="think"),
        _stream_chunk(reasoning_content="ing", content="hel"),
        _stream_chunk(content="lo"),
        _stream_chunk(
            finish_reason="__usage_only__",
            usage=SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=4,
                total_tokens=14,
            ),
        ),
        _stream_chunk(finish_reason="stop"),
    ]
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                calls=[],
                create=lambda **kwargs: (
                    client.chat.completions.calls.append(kwargs) or iter(chunks)
                ),
            )
        )
    )
    adapter = OpenAICompatibleAdapter(_config(), client)
    deltas = []

    result = adapter.complete(
        ModelRequest(messages=(Message(role=Role.USER, content="hi"),)),
        on_delta=deltas.append,
    )

    assert "".join(delta.reasoning_content for delta in deltas) == "thinking"
    assert "".join(delta.content for delta in deltas) == "hello"
    assert result.content == "hello"
    assert result.reasoning_content == "thinking"
    assert result.finish_reason is FinishReason.STOP
    assert result.usage is not None
    assert result.usage.total_tokens == 14
    assert client.chat.completions.calls[0]["stream"] is True


def test_streaming_merges_tool_call_fragments() -> None:
    chunks = [
        _stream_chunk(
            tool_calls=[
                SimpleNamespace(
                    index=0,
                    id="call-1",
                    function=SimpleNamespace(
                        name="get_weather",
                        arguments='{"loc',
                    ),
                )
            ]
        ),
        _stream_chunk(
            tool_calls=[
                SimpleNamespace(
                    index=0,
                    id=None,
                    function=SimpleNamespace(
                        name=None,
                        arguments='ation":"Beijing"}',
                    ),
                )
            ],
            finish_reason="tool_calls",
        ),
    ]
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **_: iter(chunks),
            )
        )
    )
    adapter = OpenAICompatibleAdapter(_config(), client)

    result = adapter.complete(
        ModelRequest(messages=(Message(role=Role.USER, content="weather"),)),
        on_delta=lambda _: None,
    )

    assert result.finish_reason is FinishReason.TOOL_CALLS
    assert result.tool_calls_state is OutputState.COMPLETE
    assert result.tool_calls[0].arguments == {"location": "Beijing"}


def test_stream_without_terminal_reason_is_invalid() -> None:
    chunks = [_stream_chunk(content="partial")]
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **_: iter(chunks),
            )
        )
    )
    adapter = OpenAICompatibleAdapter(_config(), client)

    with pytest.raises(ModelCallError) as error:
        adapter.complete(
            ModelRequest(messages=(Message(role=Role.USER, content="hi"),)),
            on_delta=lambda _: None,
        )

    assert error.value.category is ModelCallErrorCategory.INVALID_STREAM
