from __future__ import annotations

import json
from typing import Any, Mapping

import openai

from agent.domain.common import (
    Capability,
    Message,
    Role,
    StreamDelta,
    ToolCall,
)
from agent.domain.model_config import (
    ModelConfig,
    ReasoningHistoryMode,
    ReasoningRequestStyle,
)
from agent.domain.request import ModelRequest
from agent.domain.response import (
    FinishReason,
    ModelCallError,
    ModelCallErrorCategory,
    ModelResponse,
    OutputState,
    UsageInfo,
)
from agent.utils.exceptions import UnsupportedCapabilityError
from agent.utils.logger import get_logger

from .base import DeltaCallback, ModelAdapter, normalize_finish_reason


class OpenAICompatibleAdapter(ModelAdapter):
    SUPPORTED_CAPABILITIES = frozenset(
        {
            Capability.TOOL_CALLING,
            Capability.STREAMING,
            Capability.REASONING,
            Capability.JSON_MODE,
        }
    )

    def __init__(self, config: ModelConfig, client: Any) -> None:
        super().__init__(config)
        if config.provider_profile is None:
            raise ValueError(
                f"模型 {config.config_id!r} 缺少 provider_profile"
            )
        unsupported = (
            config.configured_capabilities - self.supported_capabilities
        )
        if unsupported:
            names = ", ".join(sorted(cap.value for cap in unsupported))
            raise UnsupportedCapabilityError(
                f"Adapter 不支持模型 {config.config_id!r} 声明的能力: {names}"
            )
        self.client = client
        self.logger = get_logger(
            "agent.adapter",
            model_id=config.config_id,
            provider=config.provider,
        )

    @property
    def supported_capabilities(self) -> frozenset[Capability]:
        return self.SUPPORTED_CAPABILITIES

    def complete(
        self,
        request: ModelRequest,
        *,
        on_delta: DeltaCallback | None = None,
        timeout_seconds: float | None = None,
    ) -> ModelResponse:
        if (
            on_delta is not None
            and Capability.STREAMING
            not in self.config.configured_capabilities
        ):
            raise UnsupportedCapabilityError(
                f"模型 {self.config.config_id!r} 未声明 streaming 能力"
            )
        payload = self._build_payload(
            request,
            stream=on_delta is not None,
        )
        if timeout_seconds is not None:
            payload["timeout"] = min(
                self.config.request_timeout_seconds,
                timeout_seconds,
            )
        self.logger.debug(
            "provider_request_prepared",
            model=self.config.model,
            protocol=self.config.protocol.value,
            message_count=len(request.messages),
            tool_count=len(request.tools),
            streaming=on_delta is not None,
            task_timeout_seconds=timeout_seconds,
            effective_timeout_seconds=payload.get("timeout"),
            max_tokens=payload.get("max_tokens"),
        )
        try:
            response = self.client.chat.completions.create(**payload)
            if on_delta is not None:
                return self._normalize_stream(response, on_delta)
            return self._normalize_response(response)
        except openai.APITimeoutError as exc:
            raise self._map_error(exc, retryable=True) from exc
        except openai.APIConnectionError as exc:
            raise self._map_error(exc, retryable=True) from exc
        except openai.RateLimitError as exc:
            raise self._map_error(exc, retryable=True) from exc
        except (
            openai.AuthenticationError,
            openai.PermissionDeniedError,
        ) as exc:
            raise self._map_error(exc, retryable=False) from exc
        except openai.InternalServerError as exc:
            raise self._map_error(exc, retryable=True) from exc
        except openai.APIError as exc:
            raise self._map_error(exc, retryable=False) from exc

    def _build_payload(
        self,
        request: ModelRequest,
        *,
        stream: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                self._serialize_message(message, request)
                for message in request.messages
            ],
            "max_tokens": (
                request.max_output_tokens
                if request.max_output_tokens is not None
                else self.config.max_output_tokens
            ),
        }
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": dict(tool.parameters),
                    },
                }
                for tool in request.tools
            ]
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.top_p is not None:
            payload["top_p"] = request.top_p
        if request.stop:
            payload["stop"] = list(request.stop)
        if request.reasoning_effort is not None:
            payload["reasoning_effort"] = request.reasoning_effort

        extra_body = dict(request.provider_options)
        if request.reasoning_enabled is not None:
            style = self.config.provider_profile.reasoning_request_style
            if style is ReasoningRequestStyle.DEEPSEEK_THINKING:
                extra_body["thinking"] = {
                    "type": "enabled" if request.reasoning_enabled else "disabled"
                }
            elif style is ReasoningRequestStyle.ENABLE_THINKING:
                extra_body["enable_thinking"] = request.reasoning_enabled
            else:
                raise UnsupportedCapabilityError(
                    f"模型 {self.config.config_id!r} 未配置 reasoning_request_style"
                )
        if extra_body:
            payload["extra_body"] = extra_body
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        return payload

    def _serialize_message(
        self, message: Message, request: ModelRequest
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "role": message.role.value,
            "content": message.content,
        }
        if message.name:
            data["name"] = message.name

        if message.role is Role.TOOL:
            if not message.tool_call_id:
                raise ValueError("tool 消息缺少 tool_call_id")
            data["tool_call_id"] = message.tool_call_id
            if message.content is None:
                data["content"] = ""
            return data

        if message.tool_calls:
            data["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(
                            dict(call.arguments),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    },
                }
                for call in message.tool_calls
            ]

        if self._should_replay_reasoning(message, request):
            data["reasoning_content"] = message.reasoning_content
        return data

    def _should_replay_reasoning(
        self, message: Message, request: ModelRequest
    ) -> bool:
        if message.reasoning_content is None:
            return False
        policy = self.config.provider_profile.reasoning_history
        if policy.mode is ReasoningHistoryMode.NEVER_REPLAY:
            return False
        if policy.mode is ReasoningHistoryMode.REQUIRED_WITH_TOOLS:
            return bool(request.tools)
        if policy.mode is ReasoningHistoryMode.PRESERVE_WHEN_ENABLED:
            return request.reasoning_enabled is not False
        return True

    def _normalize_stream(
        self,
        stream: Any,
        on_delta: DeltaCallback,
    ) -> ModelResponse:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_buffers: dict[int, dict[str, Any]] = {}
        raw_finish_reason: str | None = None
        raw_usage: Any = None
        response_id: str | None = None
        response_model: str | None = None
        chunk_count = 0
        choice_count = 0

        for chunk in stream:
            chunk_count += 1
            response_id = getattr(chunk, "id", None) or response_id
            response_model = getattr(chunk, "model", None) or response_model
            chunk_usage = getattr(chunk, "usage", None)
            if chunk_usage is not None:
                raw_usage = chunk_usage
            choices = getattr(chunk, "choices", None) or ()
            if not choices:
                continue
            choice = choices[0]
            choice_count += 1
            delta = getattr(choice, "delta", None)
            if delta is not None:
                content_delta = _safe_get(delta, "content") or ""
                reasoning_delta = _safe_get(delta, "reasoning_content") or ""
                if content_delta:
                    content_parts.append(content_delta)
                if reasoning_delta:
                    reasoning_parts.append(reasoning_delta)
                if content_delta or reasoning_delta:
                    on_delta(
                        StreamDelta(
                            content=content_delta,
                            reasoning_content=reasoning_delta,
                        )
                    )
                for raw_call in getattr(delta, "tool_calls", None) or ():
                    index = getattr(raw_call, "index", 0)
                    buffer = tool_buffers.setdefault(
                        index,
                        {
                            "id": None,
                            "name": None,
                            "arguments": [],
                        },
                    )
                    call_id = getattr(raw_call, "id", None)
                    if call_id and not buffer["id"]:
                        buffer["id"] = call_id
                    function = getattr(raw_call, "function", None)
                    name = getattr(function, "name", None)
                    if name and not buffer["name"]:
                        buffer["name"] = name
                    arguments = getattr(function, "arguments", None)
                    if isinstance(arguments, str):
                        buffer["arguments"].append(arguments)
            finish = getattr(choice, "finish_reason", None)
            if finish is not None:
                raw_finish_reason = finish

        if raw_finish_reason is None:
            raise ModelCallError(
                category=ModelCallErrorCategory.INVALID_STREAM,
                message="流式响应结束但没有终态 finish_reason",
            )

        finish_reason = normalize_finish_reason(
            raw_finish_reason, self.config
        )
        content = "".join(content_parts)
        reasoning_content = (
            "".join(reasoning_parts) if reasoning_parts else None
        )
        tool_calls, tool_state, tool_metadata = _parse_stream_tool_calls(
            tool_buffers,
            finish_reason,
        )
        metadata: dict[str, Any] = {
            "response_id": response_id,
            "model": response_model,
        }
        metadata.update(tool_metadata)
        metadata = {k: v for k, v in metadata.items() if v is not None}
        usage = _parse_usage(raw_usage)
        response = ModelResponse(
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            raw_finish_reason=raw_finish_reason,
            content_state=_output_state(
                content,
                finish_reason,
                empty_state=OutputState.ABSENT,
            ),
            reasoning_state=_output_state(
                reasoning_content,
                finish_reason,
                empty_state=OutputState.ABSENT,
            ),
            tool_calls_state=tool_state,
            usage=usage,
            provider_metadata=metadata,
        )
        self.logger.debug(
            "provider_stream_normalized",
            chunk_count=chunk_count,
            choice_count=choice_count,
            content_chars=len(content),
            reasoning_chars=len(reasoning_content or ""),
            tool_call_count=len(tool_calls),
            tool_call_state=tool_state.value,
            finish_reason=finish_reason.value,
            raw_finish_reason=raw_finish_reason,
            prompt_tokens=usage.prompt_tokens if usage else None,
            completion_tokens=usage.completion_tokens if usage else None,
        )
        return response

    def _normalize_response(self, response: Any) -> ModelResponse:
        choices = getattr(response, "choices", None)
        if not choices:
            raise ModelCallError(
                category=ModelCallErrorCategory.PROTOCOL,
                message="模型响应没有 choices",
            )
        choice = choices[0]
        raw_finish_reason = getattr(choice, "finish_reason", None)
        finish_reason = normalize_finish_reason(
            raw_finish_reason, self.config
        )

        message = getattr(choice, "message", None)
        if message is None:
            raise ModelCallError(
                category=ModelCallErrorCategory.PROTOCOL,
                message="模型响应 choice 缺少 message",
            )

        content = _safe_get(message, "content") or ""
        reasoning_content = _safe_get(message, "reasoning_content")
        raw_tool_calls = tuple(getattr(message, "tool_calls", None) or ())
        tool_calls, tool_calls_state, tool_metadata = self._parse_tool_calls(
            raw_tool_calls, finish_reason
        )

        content_state = _output_state(
            content, finish_reason, empty_state=OutputState.ABSENT
        )
        reasoning_state = _output_state(
            reasoning_content,
            finish_reason,
            empty_state=OutputState.ABSENT,
        )
        usage = _parse_usage(getattr(response, "usage", None))

        metadata: dict[str, Any] = {
            "response_id": getattr(response, "id", None),
            "model": getattr(response, "model", None),
        }
        refusal = _safe_get(message, "refusal")
        if refusal is not None:
            metadata["refusal"] = refusal
        metadata.update(tool_metadata)
        metadata = {k: v for k, v in metadata.items() if v is not None}

        result = ModelResponse(
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            raw_finish_reason=raw_finish_reason,
            content_state=content_state,
            reasoning_state=reasoning_state,
            tool_calls_state=tool_calls_state,
            usage=usage,
            provider_metadata=metadata,
        )
        self.logger.debug(
            "provider_response_normalized",
            content_chars=len(result.content),
            reasoning_chars=len(result.reasoning_content or ""),
            tool_call_count=len(result.tool_calls),
            tool_call_state=result.tool_calls_state.value,
            finish_reason=result.finish_reason.value,
            raw_finish_reason=result.raw_finish_reason,
            prompt_tokens=(
                result.usage.prompt_tokens
                if result.usage is not None
                else None
            ),
            completion_tokens=(
                result.usage.completion_tokens
                if result.usage is not None
                else None
            ),
        )
        return result

    def _parse_tool_calls(
        self,
        raw_tool_calls: tuple[Any, ...],
        finish_reason: FinishReason,
    ) -> tuple[tuple[ToolCall, ...], OutputState, dict[str, Any]]:
        if not raw_tool_calls:
            return (), OutputState.ABSENT, {}

        parsed: list[ToolCall] = []
        invalid: list[str] = []
        for index, raw_call in enumerate(raw_tool_calls):
            call_id = getattr(raw_call, "id", None)
            function = getattr(raw_call, "function", None)
            name = getattr(function, "name", None)
            raw_arguments = getattr(function, "arguments", None)
            if not call_id or not name or not isinstance(raw_arguments, str):
                invalid.append(f"tool_call[{index}] 缺少 id/name/arguments")
                continue
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError as exc:
                invalid.append(f"tool_call[{index}] 参数不是合法 JSON: {exc}")
                continue
            if not isinstance(arguments, dict):
                invalid.append(f"tool_call[{index}] 参数必须是 JSON 对象")
                continue
            parsed.append(ToolCall(id=call_id, name=name, arguments=arguments))

        if (
            invalid
            or finish_reason is not FinishReason.TOOL_CALLS
            or len(parsed) != len(raw_tool_calls)
        ):
            return (), OutputState.PARTIAL, {"tool_call_errors": invalid}
        return tuple(parsed), OutputState.COMPLETE, {}

    def _map_error(
        self, exc: openai.APIError, *, retryable: bool
    ) -> ModelCallError:
        category = _classify_openai_error(exc)
        profile = self.config.provider_profile
        raw_code = _error_code(exc)
        if raw_code and profile and raw_code in profile.error_code_map:
            category = profile.error_code_map[raw_code]

        status = getattr(exc, "status_code", None)
        if category is ModelCallErrorCategory.SERVER and status == 400:
            category = ModelCallErrorCategory.PROTOCOL
            retryable = False
        mapped = ModelCallError(
            category=category,
            message=str(exc),
            retryable=retryable,
            retry_after=_retry_after(exc),
            raw_error_code=raw_code,
            provider_metadata={"status_code": status},
        )
        self.logger.debug(
            "provider_error_mapped",
            category=mapped.category.value,
            retryable=mapped.retryable,
            retry_after=mapped.retry_after,
            raw_error_code=mapped.raw_error_code,
            status_code=status,
        )
        return mapped


SUPPORTED_CAPABILITIES = OpenAICompatibleAdapter.SUPPORTED_CAPABILITIES


def _safe_get(obj: Any, name: str) -> Any:
    value = getattr(obj, name, None)
    if value is not None:
        return value
    extra = getattr(obj, "model_extra", None)
    if isinstance(extra, Mapping):
        return extra.get(name)
    return None


def _output_state(
    value: str | None,
    finish_reason: FinishReason,
    *,
    empty_state: OutputState,
) -> OutputState:
    if not value:
        return empty_state
    if finish_reason in {
        FinishReason.STOP,
        FinishReason.TOOL_CALLS,
    }:
        return OutputState.COMPLETE
    return OutputState.PARTIAL


def _parse_usage(raw_usage: Any) -> UsageInfo | None:
    if raw_usage is None:
        return None
    prompt = getattr(raw_usage, "prompt_tokens", None)
    completion = getattr(raw_usage, "completion_tokens", None)
    total = getattr(raw_usage, "total_tokens", None)
    if not all(isinstance(v, int) for v in (prompt, completion, total)):
        return None
    return UsageInfo(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
    )


def _parse_stream_tool_calls(
    buffers: Mapping[int, Mapping[str, Any]],
    finish_reason: FinishReason,
) -> tuple[tuple[ToolCall, ...], OutputState, dict[str, Any]]:
    if not buffers:
        return (), OutputState.ABSENT, {}
    parsed: list[ToolCall] = []
    invalid: list[str] = []
    for index in sorted(buffers):
        buffer = buffers[index]
        call_id = buffer.get("id")
        name = buffer.get("name")
        raw_arguments = "".join(buffer.get("arguments", []))
        if not call_id or not name or not raw_arguments:
            invalid.append(f"tool_call[{index}] 缺少 id/name/arguments")
            continue
        try:
            arguments = json.loads(raw_arguments)
        except json.JSONDecodeError as exc:
            invalid.append(f"tool_call[{index}] 参数不是合法 JSON: {exc}")
            continue
        if not isinstance(arguments, dict):
            invalid.append(f"tool_call[{index}] 参数必须是 JSON 对象")
            continue
        parsed.append(
            ToolCall(
                id=str(call_id),
                name=str(name),
                arguments=arguments,
            )
        )
    if (
        invalid
        or finish_reason is not FinishReason.TOOL_CALLS
        or len(parsed) != len(buffers)
    ):
        return (), OutputState.PARTIAL, {"tool_call_errors": invalid}
    return tuple(parsed), OutputState.COMPLETE, {}


def _classify_openai_error(exc: openai.APIError) -> ModelCallErrorCategory:
    if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError)):
        return ModelCallErrorCategory.TRANSPORT
    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return ModelCallErrorCategory.AUTH
    if isinstance(exc, openai.RateLimitError):
        return ModelCallErrorCategory.RATE_LIMIT
    if isinstance(exc, openai.InternalServerError):
        return ModelCallErrorCategory.SERVER
    if isinstance(exc, (openai.BadRequestError, openai.NotFoundError)):
        return ModelCallErrorCategory.PROTOCOL
    return ModelCallErrorCategory.SERVER


def _error_code(exc: openai.APIError) -> str | None:
    body = getattr(exc, "body", None)
    if isinstance(body, Mapping):
        code = body.get("code")
        if code is not None:
            return str(code)
        nested = body.get("error")
        if isinstance(nested, Mapping) and nested.get("code") is not None:
            return str(nested["code"])
    return None


def _retry_after(exc: openai.APIError) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None
