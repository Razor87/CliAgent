from __future__ import annotations

import json
import math
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Mapping, Protocol

from tokenizers import Tokenizer

from agent.domain.common import Message
from agent.domain.model_config import ModelConfig
from agent.domain.request import ModelRequest
from agent.domain.response import UsageInfo
from agent.utils.logger import get_logger


class TokenizerBackend(Protocol):
    exact: bool

    def count(self, text: str) -> int: ...


@dataclass(frozen=True, slots=True)
class ConservativeEstimator:
    bytes_per_token: float = 3.0
    exact: bool = False

    def count(self, text: str) -> int:
        if not text:
            return 0
        return max(1, math.ceil(len(text.encode("utf-8")) / self.bytes_per_token))


class HuggingFaceTokenizerBackend:
    exact = True

    def __init__(self, tokenizer_path: Path) -> None:
        self._tokenizer = Tokenizer.from_file(str(tokenizer_path)).compile()

    def count(self, text: str) -> int:
        if not text:
            return 0
        return len(self._tokenizer.encode(text, add_special_tokens=False).ids)


@dataclass(frozen=True, slots=True)
class RequestTokenBudget:
    estimated_input_tokens: int
    output_reserve_tokens: int
    safety_margin_tokens: int
    total_tokens: int
    context_window: int
    exact: bool

    @property
    def fits(self) -> bool:
        return self.total_tokens <= self.context_window


class UsageCalibrator:
    def __init__(self) -> None:
        self._totals: dict[str, tuple[int, int]] = {}

    def record(
        self,
        model_id: str,
        *,
        estimated_input_tokens: int,
        actual_prompt_tokens: int,
    ) -> None:
        if estimated_input_tokens <= 0 or actual_prompt_tokens < 0:
            return
        estimated, actual = self._totals.get(model_id, (0, 0))
        self._totals[model_id] = (
            estimated + estimated_input_tokens,
            actual + actual_prompt_tokens,
        )

    def factor(self, model_id: str) -> float:
        estimated, actual = self._totals.get(model_id, (0, 0))
        if estimated <= 0 or actual <= 0:
            return 1.0
        return min(2.0, max(0.5, actual / estimated))


class TokenCounter:
    def __init__(
        self,
        configs: Mapping[str, ModelConfig],
        *,
        resource_root: Path | None = None,
        calibrator: UsageCalibrator | None = None,
    ) -> None:
        self.configs = dict(configs)
        self.resource_root = resource_root
        self.calibrator = calibrator or UsageCalibrator()
        self._backends: dict[str, TokenizerBackend] = {}
        self.logger = get_logger("agent.token_counter")

    def count_text(self, model_id: str, text: str) -> int:
        return self._backend(model_id).count(text)

    def estimate_request(
        self,
        model_id: str,
        request: ModelRequest,
    ) -> RequestTokenBudget:
        config = self._config(model_id)
        backend = self._backend(model_id)

        input_parts = [self._count_messages(backend, request.messages)]
        input_parts.append(
            8
            + sum(
                backend.count(_canonical_tool(tool))
                for tool in request.tools
            )
        )
        input_parts.append(16)  # request envelope and template overhead
        estimated = max(0, math.ceil(sum(input_parts) * self.calibrator.factor(model_id)))

        output_reserve = (
            request.max_output_tokens
            if request.max_output_tokens is not None
            else config.max_output_tokens
        )
        tokenizer = config.tokenizer
        ratio = tokenizer.safety_margin_ratio if tokenizer else 0.10
        minimum = tokenizer.minimum_margin_tokens if tokenizer else 256
        margin = max(math.ceil(estimated * ratio), minimum)
        total = estimated + output_reserve + margin
        return RequestTokenBudget(
            estimated_input_tokens=estimated,
            output_reserve_tokens=output_reserve,
            safety_margin_tokens=margin,
            total_tokens=total,
            context_window=config.context_window,
            exact=backend.exact,
        )

    def record_usage(
        self,
        model_id: str,
        *,
        estimated_input_tokens: int,
        usage: UsageInfo,
    ) -> None:
        self.calibrator.record(
            model_id,
            estimated_input_tokens=estimated_input_tokens,
            actual_prompt_tokens=usage.prompt_tokens,
        )
        self.logger.debug(
            "token_usage_recorded",
            model_id=model_id,
            estimated_input_tokens=estimated_input_tokens,
            actual_prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            calibration_factor=self.calibrator.factor(model_id),
        )

    def _count_messages(
        self, backend: TokenizerBackend, messages: tuple[Message, ...]
    ) -> int:
        total = 0
        for message in messages:
            total += 4  # role and message framing
            total += backend.count(message.content or "")
            total += backend.count(message.reasoning_content or "")
            for call in message.tool_calls:
                total += backend.count(
                    json.dumps(
                        {
                            "id": call.id,
                            "name": call.name,
                            "arguments": dict(call.arguments),
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )
        return total

    def _backend(self, model_id: str) -> TokenizerBackend:
        if model_id in self._backends:
            return self._backends[model_id]
        config = self._config(model_id)
        tokenizer = config.tokenizer
        if tokenizer is None:
            backend: TokenizerBackend = ConservativeEstimator()
        else:
            backend = self._load_tokenizer_backend(tokenizer.id)
        self._backends[model_id] = backend
        self.logger.debug(
            "tokenizer_backend_selected",
            model_id=model_id,
            tokenizer_id=tokenizer.id if tokenizer else None,
            backend=type(backend).__name__,
            exact=backend.exact,
        )
        return backend

    def _load_tokenizer_backend(self, tokenizer_id: str) -> TokenizerBackend:
        if self.resource_root is not None:
            tokenizer_path = self.resource_root / tokenizer_id / "tokenizer.json"
            if tokenizer_path.is_file():
                return HuggingFaceTokenizerBackend(tokenizer_path)
            return ConservativeEstimator()
        try:
            resource = resources.files("agent").joinpath(
                "resources", "tokenizers", tokenizer_id, "tokenizer.json"
            )
            if not resource.is_file():
                return ConservativeEstimator()
            with resources.as_file(resource) as tokenizer_path:
                return HuggingFaceTokenizerBackend(tokenizer_path)
        except (FileNotFoundError, ModuleNotFoundError, OSError):
            return ConservativeEstimator()

    def _config(self, model_id: str) -> ModelConfig:
        try:
            return self.configs[model_id]
        except KeyError as exc:
            raise KeyError(f"未知模型配置: {model_id}") from exc


def _canonical_tool(tool: object) -> str:
    return json.dumps(
        {
            "name": getattr(tool, "name"),
            "description": getattr(tool, "description"),
            "parameters": dict(getattr(tool, "parameters")),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
