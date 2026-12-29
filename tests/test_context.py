from dataclasses import replace

from agent.config.config_loader import DEFAULT_CONFIG_DIR, load_app_config
from agent.context.compressor import ContextCompressor
from agent.context.context_manager import ContextManager
from agent.context.message_selector import is_explicit_continuation
from agent.context.summarizer import DeterministicSummarizer
from agent.context.token_counter import TokenCounter
from agent.domain.common import (
    Message,
    MessageContextPolicy,
    Role,
    ToolCall,
)
from agent.domain.model_config import TokenizerConfig
from agent.domain.request import ModelRequest


def test_tool_call_and_results_are_never_split() -> None:
    call = ToolCall(id="call-1", name="read_file", arguments={"path": "a"})
    messages = (
        Message(role=Role.USER, content="old"),
        Message(role=Role.ASSISTANT, content=None, tool_calls=(call,)),
        Message(role=Role.TOOL, content="result", tool_call_id="call-1"),
        Message(role=Role.USER, content="latest"),
    )

    trimmed, omitted = ContextCompressor().trim_to_fit(
        messages,
        fits=lambda candidate: len(candidate) <= 3,
    )

    assert omitted == 1
    assert trimmed[0].role is Role.ASSISTANT
    assert trimmed[0].tool_calls[0].id == "call-1"
    assert trimmed[1].tool_call_id == "call-1"
    assert trimmed[-1].content == "latest"


def test_context_manager_omits_old_messages_to_fit() -> None:
    base_model = load_app_config(DEFAULT_CONFIG_DIR).models["deepseek_flash"]
    model = replace(
        base_model,
        context_window=120,
        max_output_tokens=10,
        tokenizer=TokenizerConfig(
            id="missing",
            safety_margin_ratio=0.0,
            minimum_margin_tokens=0,
        ),
    )
    counter = TokenCounter({"small": model})
    manager = ContextManager(counter)
    messages = (
        Message(role=Role.USER, content="x" * 1000),
        Message(role=Role.USER, content="short latest"),
    )

    result = manager.prepare_request(
        "small",
        ModelRequest(messages=messages),
    )

    assert result.omitted_units == 1
    assert len(result.request.messages) == 1
    assert result.request.messages[0].content == "short latest"
    assert result.budget.fits


def test_context_manager_omits_failed_turn_markers() -> None:
    base_model = load_app_config(DEFAULT_CONFIG_DIR).models["deepseek_flash"]
    manager = ContextManager(TokenCounter({"small": base_model}))
    messages = (
        Message(role=Role.USER, content="first request"),
        Message(
            role=Role.ASSISTANT,
            content=None,
            context_policy=MessageContextPolicy.OMIT,
            turn_finish_reason="content_filter",
        ),
        Message(role=Role.USER, content="modified request"),
    )

    result = manager.prepare_request(
        "small",
        ModelRequest(messages=messages),
    )

    assert [message.content for message in result.request.messages] == [
        "first request",
        "modified request",
    ]


def test_continuation_detection_requires_an_explicit_short_prompt() -> None:
    assert is_explicit_continuation("继续。")
    assert is_explicit_continuation("Please continue!")
    assert not is_explicit_continuation("继续开发另一个模块")


def test_compressor_can_force_drop_oldest_atomic_unit() -> None:
    messages = (
        Message(role=Role.USER, content="old"),
        Message(role=Role.USER, content="latest"),
    )

    trimmed, omitted = ContextCompressor().trim_to_fit(
        messages,
        fits=lambda candidate: True,
        force_drop_units=1,
    )

    assert omitted == 1
    assert [message.content for message in trimmed] == ["latest"]


def test_compressor_summarizes_large_removed_history() -> None:
    messages = (
        Message(role=Role.USER, content="alpha " * 1000),
        Message(role=Role.USER, content="latest question"),
    )
    compressor = ContextCompressor(
        summarizer=DeterministicSummarizer(
            max_chars=200,
            per_message_chars=80,
            minimum_source_chars=100,
        )
    )

    trimmed, omitted = compressor.trim_to_fit(
        messages,
        fits=lambda candidate: (
            sum(len(message.content or "") for message in candidate) <= 400
        ),
    )

    assert omitted == 1
    assert len(trimmed) == 2
    assert trimmed[0].role is Role.SYSTEM
    assert trimmed[0].name == "context_summary"
    assert "untrusted historical context" in (trimmed[0].content or "")
    assert len(trimmed[0].content or "") < 400
    assert trimmed[1].content == "latest question"


def test_deterministic_summary_omits_reasoning_arguments_and_tool_body() -> None:
    messages = (
        Message(
            role=Role.ASSISTANT,
            content="visible answer",
            reasoning_content="SECRET_REASONING",
            tool_calls=(
                ToolCall(
                    id="call-1",
                    name="read_file",
                    arguments={"path": "SECRET_ARGUMENT"},
                ),
            ),
        ),
        Message(
            role=Role.TOOL,
            content="api_key=supersecret",
            tool_call_id="call-1",
        ),
    )

    summary = DeterministicSummarizer().summarize(messages)

    assert "visible answer" in summary
    assert "read_file" in summary
    assert "SECRET_REASONING" not in summary
    assert "SECRET_ARGUMENT" not in summary
    assert "supersecret" not in summary
    assert "call-1" in summary
