"""模型请求前的上下文选择、裁剪和预算校验。

ContextManager 是 Token 预算编排层：先过滤不应回放的历史消息，再在不拆分
工具调用配对的前提下裁剪，最后用模型自己的计数器确认“输入 + 输出预留 +
安全余量”能放入上下文窗口。这里不决定安全授权，也不解析供应商协议。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Sequence

from agent.domain.common import Message
from agent.domain.request import ModelRequest
from agent.utils.exceptions import AgentError
from agent.utils.logger import get_logger

from .compressor import ContextCompressor
from .message_selector import select_context_messages
from .summarizer import DeterministicSummarizer
from .token_counter import RequestTokenBudget, TokenCounter


@dataclass(frozen=True, slots=True)
class ContextBuildResult:
    """一次上下文准备的结果及压缩统计。"""

    request: ModelRequest
    budget: RequestTokenBudget
    omitted_units: int


class ContextManager:
    """把持久化历史转换为本次模型请求可安全发送的消息集合。"""

    def __init__(
        self,
        token_counter: TokenCounter,
        compressor: ContextCompressor | None = None,
    ) -> None:
        """保存计数器并创建默认压缩器。"""
        self.token_counter = token_counter
        self.compressor = compressor or ContextCompressor(
            DeterministicSummarizer()
        )
        self.logger = get_logger("agent.context.manager")

    def prepare_request(
        self,
        model_id: str,
        request: ModelRequest,
        *,
        force_drop_units: int = 0,
    ) -> ContextBuildResult:
        """选择、裁剪并验证一条 ModelRequest。

        `force_drop_units` 用于上下文超窗后的第二次尝试，强制丢弃额外的
        最早历史单元。最终仍超预算时抛出 AgentError，绝不把超窗请求发给模型。
        """
        context_request = replace(
            request,
            messages=select_context_messages(request.messages),
        )
        self.logger.debug(
            "context_messages_selected",
            model_id=model_id,
            input_message_count=len(request.messages),
            selected_message_count=len(context_request.messages),
            force_drop_units=force_drop_units,
        )

        def evaluate(
            messages: Sequence[Message],
        ) -> RequestTokenBudget:
            """对任意候选消息集合重新计算完整请求预算。"""
            candidate = replace(context_request, messages=tuple(messages))
            return self.token_counter.estimate_request(model_id, candidate)

        def fits(messages: tuple[Message, ...]) -> bool:
            """提供给压缩器的可回调判断，保证裁剪决策使用真实预算。"""
            return evaluate(messages).fits

        messages, omitted = self.compressor.trim_to_fit(
            context_request.messages,
            fits=fits,
            force_drop_units=force_drop_units,
        )
        final_request = replace(context_request, messages=messages)
        budget = self.token_counter.estimate_request(model_id, final_request)
        if not budget.fits:
            # 压缩器已经尽力；仍不满足时失败关闭，避免触发供应商超窗错误。
            self.logger.debug(
                "context_budget_exceeded",
                model_id=model_id,
                required_tokens=budget.total_tokens,
                context_window=budget.context_window,
                omitted_units=omitted,
            )
            raise AgentError(
                "上下文裁剪后仍超过模型窗口: "
                f"required={budget.total_tokens}, "
                f"limit={budget.context_window}"
            )
        self.logger.debug(
            "context_budget_final",
            model_id=model_id,
            final_message_count=len(final_request.messages),
            omitted_units=omitted,
            estimated_input_tokens=budget.estimated_input_tokens,
            output_reserve_tokens=budget.output_reserve_tokens,
            total_tokens=budget.total_tokens,
            context_window=budget.context_window,
            exact_tokenizer=budget.exact,
        )
        return ContextBuildResult(
            request=final_request,
            budget=budget,
            omitted_units=omitted,
        )
