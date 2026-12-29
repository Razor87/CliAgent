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
    request: ModelRequest
    budget: RequestTokenBudget
    omitted_units: int


class ContextManager:
    def __init__(
        self,
        token_counter: TokenCounter,
        compressor: ContextCompressor | None = None,
    ) -> None:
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
            candidate = replace(context_request, messages=tuple(messages))
            return self.token_counter.estimate_request(model_id, candidate)

        def fits(messages: tuple[Message, ...]) -> bool:
            return evaluate(messages).fits

        messages, omitted = self.compressor.trim_to_fit(
            context_request.messages,
            fits=fits,
            force_drop_units=force_drop_units,
        )
        final_request = replace(context_request, messages=messages)
        budget = self.token_counter.estimate_request(model_id, final_request)
        if not budget.fits:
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
