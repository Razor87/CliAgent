from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import pytest
from openai import OpenAI

from agent.adapters.openai_compatible import OpenAICompatibleAdapter
from agent.bootstrap import build_application
from agent.config.config_loader import DEFAULT_CONFIG_DIR, load_app_config
from agent.domain.common import Message, Role
from agent.domain.request import ModelRequest
from agent.domain.response import FinishReason, OutputState


class _SSEHandler(BaseHTTPRequestHandler):
    chunks: list[dict[str, Any]] = []
    requests: list[dict[str, Any]] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length)
        self.requests.append(json.loads(body.decode("utf-8")))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        for chunk in self.chunks:
            payload = json.dumps(chunk, ensure_ascii=False)
            self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, format: str, *args: object) -> None:
        return None


def _serve(chunks: list[dict[str, Any]]):
    handler = type(
        "BoundSSEHandler",
        (_SSEHandler,),
        {"chunks": chunks, "requests": []},
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(
        target=server.serve_forever,
        daemon=True,
    )
    thread.start()
    return server, handler, thread


def _chunk(
    *,
    content: str | None = None,
    reasoning_content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    delta: dict[str, Any] = {"role": "assistant"}
    if content is not None:
        delta["content"] = content
    if reasoning_content is not None:
        delta["reasoning_content"] = reasoning_content
    if tool_calls is not None:
        delta["tool_calls"] = tool_calls
    choices = (
        [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ]
        if finish_reason != "__usage_only__"
        else []
    )
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "deepseek-flash",
        "choices": choices,
        "usage": usage,
    }


@pytest.mark.sse
def test_openai_sdk_streaming_over_real_http_sse() -> None:
    chunks = [
        _chunk(reasoning_content="think"),
        _chunk(reasoning_content="ing", content="hel"),
        _chunk(content="lo"),
        _chunk(
            finish_reason="__usage_only__",
            usage={
                "prompt_tokens": 10,
                "completion_tokens": 3,
                "total_tokens": 13,
            },
        ),
        _chunk(finish_reason="stop"),
    ]
    server, handler, thread = _serve(chunks)
    try:
        client = OpenAI(
            api_key="test",
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            timeout=5,
            max_retries=0,
        )
        config = load_app_config(DEFAULT_CONFIG_DIR).models["deepseek_flash"]
        adapter = OpenAICompatibleAdapter(config, client)
        deltas = []

        result = adapter.complete(
            ModelRequest(
                messages=(Message(role=Role.USER, content="hello"),),
            ),
            on_delta=deltas.append,
        )

        assert "".join(delta.reasoning_content for delta in deltas) == "thinking"
        assert "".join(delta.content for delta in deltas) == "hello"
        assert result.content == "hello"
        assert result.reasoning_content == "thinking"
        assert result.finish_reason is FinishReason.STOP
        assert result.usage is not None
        assert result.usage.total_tokens == 13
        request = handler.requests[0]
        assert request["stream"] is True
        assert request["stream_options"] == {"include_usage": True}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.sse
def test_openai_sdk_streaming_tool_call_fragments() -> None:
    chunks = [
        _chunk(
            tool_calls=[
                {
                    "index": 0,
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "arguments": '{"loc',
                    },
                }
            ]
        ),
        _chunk(
            tool_calls=[
                {
                    "index": 0,
                    "function": {
                        "arguments": 'ation":"Beijing"}',
                    },
                }
            ]
        ),
        _chunk(finish_reason="tool_calls"),
    ]
    server, _, thread = _serve(chunks)
    try:
        client = OpenAI(
            api_key="test",
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            timeout=5,
            max_retries=0,
        )
        config = load_app_config(DEFAULT_CONFIG_DIR).models["deepseek_flash"]
        adapter = OpenAICompatibleAdapter(config, client)

        result = adapter.complete(
            ModelRequest(
                messages=(Message(role=Role.USER, content="weather"),),
            ),
            on_delta=lambda _: None,
        )

        assert result.finish_reason is FinishReason.TOOL_CALLS
        assert result.tool_calls_state is OutputState.COMPLETE
        assert result.tool_calls[0].name == "get_weather"
        assert result.tool_calls[0].arguments == {"location": "Beijing"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.live
def test_live_provider_streaming_smoke(tmp_path) -> None:
    model_id = os.getenv("AGENT_TEST_LIVE_MODEL")
    if not model_id:
        pytest.skip("AGENT_TEST_LIVE_MODEL 未设置")

    application = build_application(data_dir=tmp_path)
    adapter = application.create_model(model_id)
    deltas = []

    result = adapter.complete(
        ModelRequest(
            messages=(
                Message(
                    role=Role.USER,
                    content="Reply with exactly: streaming-ok",
                ),
            ),
        ),
        on_delta=deltas.append,
    )

    assert result.finish_reason is FinishReason.STOP
    assert result.content
    assert deltas
