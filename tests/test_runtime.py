"""共享 AgentRuntime 的前端无关行为测试。"""

from types import SimpleNamespace

import pytest

from agent.domain.execution import CancellationToken
from agent.runtime import AgentRuntime


class _FakeCompletions:
    """记录模型调用并返回固定文本响应的测试桩。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create(self, **kwargs):
        """接受请求并向测试暴露调用参数。"""
        self.calls.append(kwargs)
        return SimpleNamespace(
            id="response-runtime",
            model=kwargs["model"],
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(
                        content="runtime ok",
                        reasoning_content=None,
                        tool_calls=None,
                    ),
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=5,
                completion_tokens=2,
                total_tokens=7,
            ),
        )


class _FakeClient:
    """提供与 OpenAI 客户端相同最小结构的测试桩。"""

    def __init__(self) -> None:
        self.completions = _FakeCompletions()
        self.chat = SimpleNamespace(completions=self.completions)


def test_runtime_reuses_conversation_across_turns(tmp_path) -> None:
    """CLI/TUI/GUI 共用的运行时应在同一会话中连续追加历史。"""
    client = _FakeClient()
    with AgentRuntime.from_config(
        env={"DEEPSEEK_API_KEY": "test-secret"},
        client_factory=lambda **_: client,
        data_dir=tmp_path,
    ) as runtime:
        assert "code_review" in runtime.skill_names()
        conversation_id = runtime.new_conversation_id()

        first = runtime.run_turn(
            "hello",
            conversation_id=conversation_id,
        )
        second = runtime.run_turn(
            "follow up",
            conversation_id=conversation_id,
        )

        assert first.completed
        assert second.completed
        assert second.conversation_id == conversation_id
        assert len(client.completions.calls[1]["messages"]) == 3
        messages = runtime.read_messages(conversation_id)
        assert [message.role.value for message in messages] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]


def test_runtime_cancellation_prevents_model_call(tmp_path) -> None:
    """前端取消令牌应通过共享运行时传到 AgentLoop。"""
    client = _FakeClient()
    cancellation = CancellationToken()
    cancellation.cancel()

    with AgentRuntime.from_config(
        env={"DEEPSEEK_API_KEY": "test-secret"},
        client_factory=lambda **_: client,
        data_dir=tmp_path,
    ) as runtime:
        result = runtime.run_turn(
            "do not send",
            cancellation=cancellation,
        )

    assert not result.completed
    assert client.completions.calls == []
    assert result.notice == "已停止生成"


def test_closed_runtime_rejects_new_turns(tmp_path) -> None:
    """关闭运行时后不能继续使用已释放的数据库和沙箱资源。"""
    runtime = AgentRuntime.from_config(
        env={"DEEPSEEK_API_KEY": "test-secret"},
        client_factory=lambda **_: _FakeClient(),
        data_dir=tmp_path,
    )
    runtime.close()
    runtime.close()

    assert runtime.is_closed
    with pytest.raises(RuntimeError, match="AgentRuntime 已关闭"):
        runtime.run_turn("after close")
