"""模型 Token 估算、请求预算与 usage 校准。

本地词表用于请求前快速估算；没有对应词表时退化为保守字符估算。供应商
返回的 usage 会在调用后用于校准估算系数，但校准结果只允许在有限范围内
变化，防止异常响应破坏后续预算。
"""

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
    """可替换的 Token 计数后端。"""

    exact: bool

    def count(self, text: str) -> int:
        """返回文本在该后端下的 Token 计数。"""
        ...


@dataclass(frozen=True, slots=True)
class ConservativeEstimator:
    """无语料库时使用的保守字节估算器。"""

    bytes_per_token: float = 3.0
    exact: bool = False

    def count(self, text: str) -> int:
        """按 UTF-8 字节数估算 Token，保证空文本为零。"""
        if not text:
            return 0
        return max(1, math.ceil(len(text.encode("utf-8")) / self.bytes_per_token))


class HuggingFaceTokenizerBackend:
    """使用打包 HuggingFace tokenizer.json 的精确本地计数器。"""

    exact = True

    def __init__(self, tokenizer_path: Path) -> None:
        """加载并编译词表；构造失败会由 TokenCounter 回退到估算器。"""
        self._tokenizer = Tokenizer.from_file(str(tokenizer_path)).compile()

    def count(self, text: str) -> int:
        """计算不含特殊 Token 的真实词表 Token 数。"""
        if not text:
            return 0
        return len(self._tokenizer.encode(text, add_special_tokens=False).ids)


@dataclass(frozen=True, slots=True)
class RequestTokenBudget:
    """一次请求的输入、输出预留、安全余量和窗口占用。"""

    estimated_input_tokens: int
    output_reserve_tokens: int
    safety_margin_tokens: int
    total_tokens: int
    context_window: int
    exact: bool

    @property
    def fits(self) -> bool:
        """完整预算是否不超过模型上下文窗口。"""
        return self.total_tokens <= self.context_window


class UsageCalibrator:
    """按模型累计估算值与供应商实际 usage 的比例。"""

    def __init__(self) -> None:
        self._totals: dict[str, tuple[int, int]] = {}

    def record(
        self,
        model_id: str,
        *,
        estimated_input_tokens: int,
        actual_prompt_tokens: int,
    ) -> None:
        """累计有效样本；非法计数直接忽略，不污染校准结果。"""
        if estimated_input_tokens <= 0 or actual_prompt_tokens < 0:
            return
        estimated, actual = self._totals.get(model_id, (0, 0))
        self._totals[model_id] = (
            estimated + estimated_input_tokens,
            actual + actual_prompt_tokens,
        )

    def factor(self, model_id: str) -> float:
        """返回限制在 0.5 到 2.0 的校准系数。"""
        estimated, actual = self._totals.get(model_id, (0, 0))
        if estimated <= 0 or actual <= 0:
            return 1.0
        return min(2.0, max(0.5, actual / estimated))


class TokenCounter:
    """按模型配置创建计数器并计算请求预算。"""

    def __init__(
        self,
        configs: Mapping[str, ModelConfig],
        *,
        resource_root: Path | None = None,
        calibrator: UsageCalibrator | None = None,
    ) -> None:
        """保存模型配置和可选资源根目录，并延迟加载词表。"""
        self.configs = dict(configs)
        self.resource_root = resource_root
        self.calibrator = calibrator or UsageCalibrator()
        self._backends: dict[str, TokenizerBackend] = {}
        self.logger = get_logger("agent.token_counter")

    def count_text(self, model_id: str, text: str) -> int:
        """计算任意文本在指定模型词表下的 Token 数。"""
        return self._backend(model_id).count(text)

    def estimate_request(
        self,
        model_id: str,
        request: ModelRequest,
    ) -> RequestTokenBudget:
        """估算完整模型请求，并预留输出空间和安全余量。"""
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

        # 输出预算必须从上下文窗口里预留，否则输入刚好贴满时必然超窗。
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
        """记录供应商实际 usage，并输出只含计数元数据的调试日志。"""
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
        """逐条统计正文、推理内容和规范化工具调用参数。"""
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
        """按模型缓存词表后端；缺少资源时自动降级为保守估算。"""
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
        """从显式资源目录或包内 resources 加载 tokenizer.json。"""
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
            # 资源不可用不是请求失败条件，但必须明确标记为非精确估算。
            return ConservativeEstimator()

    def _config(self, model_id: str) -> ModelConfig:
        """读取模型配置；未知 ID 直接抛出 KeyError，便于启动期暴露配置错误。"""
        try:
            return self.configs[model_id]
        except KeyError as exc:
            raise KeyError(f"未知模型配置: {model_id}") from exc


def _canonical_tool(tool: object) -> str:
    """用稳定键顺序 JSON 表示工具 Schema，避免字典顺序影响预算结果。"""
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
