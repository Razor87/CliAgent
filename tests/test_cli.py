from __future__ import annotations

from types import SimpleNamespace

from agent.bootstrap import build_application
from agent.core.agent_loop import AgentRunResult
from agent.domain.response import (
    FinishReason,
    ModelResponse,
    OutputState,
)
from agent.entrypoints.cli import _OutputPrinter, run_chat, run_once


class FakeCompletions:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            id="response-1",
            model=kwargs["model"],
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(
                        content="ok",
                        reasoning_content=None,
                        tool_calls=None,
                    ),
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=5,
                completion_tokens=1,
                total_tokens=6,
            ),
        )


class FakeClient:
    def __init__(self) -> None:
        self.completions = FakeCompletions()
        self.chat = SimpleNamespace(completions=self.completions)


def test_bootstrap_and_run_once(tmp_path) -> None:
    client = FakeClient()
    application = build_application(
        env={"DEEPSEEK_API_KEY": "test-secret"},
        client_factory=lambda **_: client,
        data_dir=tmp_path,
    )
    assert application.create_agent().model_retry.max_attempts == 2

    result = run_once(
        "hello",
        application=application,
        conversation_id="conv-1",
    )

    assert result.completed
    assert result.response.content == "ok"
    assert result.conversation_id == "conv-1"
    messages = application.message_repository.list("conv-1")
    assert [message.role.value for message in messages] == ["user", "assistant"]
    assert application.token_counter.calibrator.factor("deepseek_flash") < 1.0

    run_once(
        "follow up",
        application=application,
        conversation_id="conv-1",
    )
    assert len(client.completions.calls[1]["messages"]) == 3

    run_once(
        "please review this code",
        application=application,
        conversation_id="conv-skill",
        requested_skills=("code_review",),
    )
    skill_call = client.completions.calls[2]
    assert skill_call["messages"][0]["role"] == "system"
    assert "Code Review" in skill_call["messages"][0]["content"]


def test_interactive_chat_reuses_persistent_conversation(tmp_path) -> None:
    client = FakeClient()
    application = build_application(
        env={"DEEPSEEK_API_KEY": "test-secret"},
        client_factory=lambda **_: client,
        data_dir=tmp_path,
    )
    prompts = iter(["hello", "follow up", "/exit"])
    output: list[str] = []

    exit_code = run_chat(
        application=application,
        conversation_id="conv-chat",
        streaming=False,
        input_fn=lambda _: next(prompts),
        write_fn=output.append,
    )

    assert exit_code == 0
    assert "ok\n" in output
    messages = application.message_repository.list("conv-chat")
    assert [message.role.value for message in messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert len(client.completions.calls[1]["messages"]) == 3


def test_output_printer_does_not_render_filtered_content() -> None:
    output: list[str] = []
    printer = _OutputPrinter(show_reasoning=False, write_fn=output.append)
    result = AgentRunResult(
        response=ModelResponse(
            content="do not render this blocked body",
            reasoning_content=None,
            tool_calls=(),
            finish_reason=FinishReason.CONTENT_FILTER,
            raw_finish_reason="content_filter",
            content_state=OutputState.PARTIAL,
            reasoning_state=OutputState.ABSENT,
            tool_calls_state=OutputState.ABSENT,
            usage=None,
        ),
        iterations=1,
        completed=False,
        notice="本轮被上游安全策略拦截，请修改输入或切换模型后重试",
    )

    printer.render_result(result, streaming=False)

    rendered = "".join(output)
    assert "blocked body" not in rendered
    assert "安全策略拦截" in rendered


def test_output_printer_renders_length_partial_after_notice() -> None:
    output: list[str] = []
    printer = _OutputPrinter(show_reasoning=False, write_fn=output.append)
    result = AgentRunResult(
        response=ModelResponse(
            content="partial body",
            reasoning_content=None,
            tool_calls=(),
            finish_reason=FinishReason.LENGTH,
            raw_finish_reason="length",
            content_state=OutputState.PARTIAL,
            reasoning_state=OutputState.ABSENT,
            tool_calls_state=OutputState.ABSENT,
            usage=None,
        ),
        iterations=1,
        completed=False,
        notice="模型输出达到长度上限，可发送“继续”延续本轮输出",
    )

    printer.render_result(result, streaming=False)

    rendered = "".join(output)
    assert "长度上限" in rendered
    assert "partial body" in rendered
