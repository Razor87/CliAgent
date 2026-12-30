"""Agent 的核心执行循环。

AgentLoop 负责在“模型请求 -> 工具执行 -> 工具结果回填 -> 再次请求”之间
推进，直到模型正常结束、进入明确终态或达到最大迭代次数。它统一处理：
上下文预算与裁剪、模型错误重试、任务取消/超时、消息配对和终止原因策略。

安全授权和具体工具执行不在这里实现；每次工具调用都交给 ToolExecutor，
从而保证所有副作用都经过同一安全与审计边界。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from uuid import uuid4

from agent.adapters.base import DeltaCallback, ModelAdapter
from agent.context.context_manager import ContextManager
from agent.context.message_selector import select_context_messages
from agent.context.token_counter import RequestTokenBudget, TokenCounter
from agent.domain.common import Message, MessageContextPolicy
from agent.domain.execution import TaskBudget
from agent.domain.request import ModelRequest
from agent.domain.response import (
    FinishReason,
    ModelCallError,
    ModelResponse,
    OutputState,
)
from agent.tools.executor import ToolExecutor
from agent.tools.spec import ToolContext
from agent.utils.exceptions import (
    AgentError,
    TaskCancelledError,
    TaskTimeoutError,
)
from agent.utils.logger import get_logger

from .message_manager import MessageManager
from .model_retry import ModelRetryPolicy


@dataclass(frozen=True, slots=True)
class AgentRunResult:
    """一次 Agent 运行的最终结果和可展示提示。"""

    response: ModelResponse
    iterations: int
    completed: bool
    notice: str | None = None
    conversation_id: str | None = None
    task_id: str | None = None


class AgentLoop:
    """单任务 Agent 执行状态机。"""

    def __init__(
        self,
        *,
        adapter: ModelAdapter,
        tool_executor: ToolExecutor,
        tool_context: ToolContext,
        message_manager: MessageManager | None = None,
        token_counter: TokenCounter | None = None,
        context_manager: ContextManager | None = None,
        system_messages: tuple[Message, ...] = (),
        on_delta: DeltaCallback | None = None,
        max_iterations: int = 8,
        model_retry: ModelRetryPolicy | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        task_timeout_seconds: float | None = 1800.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """初始化循环约束和可注入的时间/睡眠依赖，便于确定性测试。"""
        if max_iterations <= 0:
            raise ValueError("max_iterations 必须大于 0")
        self.adapter = adapter
        self.tool_executor = tool_executor
        self.tool_context = tool_context
        self.message_manager = message_manager or MessageManager()
        self.token_counter = token_counter
        self.context_manager = context_manager
        self.system_messages = system_messages
        self.on_delta = on_delta
        self.max_iterations = max_iterations
        self.model_retry = model_retry or ModelRetryPolicy()
        self._sleep = sleep_fn
        if task_timeout_seconds is not None and task_timeout_seconds <= 0:
            raise ValueError("task_timeout_seconds 必须大于 0")
        self.task_timeout_seconds = task_timeout_seconds
        self._clock = clock
        self._current_iteration = 0
        self.logger = get_logger(
            "agent.loop",
            model_id=adapter.config.config_id,
        )

    def run(self, prompt: str) -> AgentRunResult:
        """执行一条用户提示，并保证任务结束时清理工具任务上下文。

        如果调用方没有提供 TaskBudget 或 trace_id，会在这里补齐；取消异常
        被转换成明确的 CANCELLED_BY_USER 结果，而不是向 CLI 泄漏内部异常。
        """
        if self.tool_context.task_budget is None:
            deadline = (
                None
                if self.task_timeout_seconds is None
                else self._clock() + self.task_timeout_seconds
            )
            self.tool_context = replace(
                self.tool_context,
                task_budget=TaskBudget(deadline_monotonic=deadline),
            )
        if self.tool_context.trace_id is None:
            self.tool_context = replace(
                self.tool_context,
                trace_id=uuid4().hex,
            )
        self.logger = self.logger.bind_context(
            trace_id=self.tool_context.trace_id,
            conversation_id=self.tool_context.conversation_id,
            task_id=self.tool_context.task_id,
        )
        self.logger.info(
            "agent_run_started",
            prompt_chars=len(prompt),
            max_iterations=self.max_iterations,
            task_timeout_seconds=self.task_timeout_seconds,
        )
        self.message_manager.add_user(prompt)
        try:
            try:
                result = self._run_loop()
                self.logger.info(
                    "agent_run_completed",
                    iterations=result.iterations,
                    completed=result.completed,
                    finish_reason=result.response.finish_reason.value,
                    raw_finish_reason=result.response.raw_finish_reason,
                    has_notice=result.notice is not None,
                )
                return result
            except TaskCancelledError:
                # 取消也要写入一条 OMIT 的终止标记，便于审计和恢复。
                self.logger.info("agent_run_cancelled")
                response = _cancelled_response()
                self._record_terminal_marker(response)
                return AgentRunResult(
                    response=response,
                    iterations=max(1, self._current_iteration),
                    completed=False,
                    notice="已停止生成",
                    conversation_id=self.tool_context.conversation_id,
                    task_id=self.tool_context.task_id,
                )
        finally:
            # 无论成功、失败或取消，都结束本任务的临时工具状态。
            self.tool_executor.close_task(self.tool_context.task_id)

    def _run_loop(self) -> AgentRunResult:
        """按迭代推进模型与工具，并执行终止原因策略。"""
        tools = self.tool_executor.tool_definitions()

        for iteration in range(1, self.max_iterations + 1):
            self._current_iteration = iteration
            self._ensure_task_active()
            self.logger.debug(
                "agent_iteration_started",
                iteration=iteration,
                message_count=len(self.message_manager.messages),
                tool_definition_count=len(tools),
            )
            base_request = ModelRequest(
                # 上下文选择器在请求前移除被标记为 OMIT 的无效轮次。
                messages=select_context_messages(
                    self.system_messages + self.message_manager.messages
                ),
                tools=tools,
            )
            response = self._complete_with_context_retry(base_request)
            self._ensure_task_active()
            self.logger.debug(
                "model_response_received",
                iteration=iteration,
                finish_reason=response.finish_reason.value,
                raw_finish_reason=response.raw_finish_reason,
                content_chars=len(response.content),
                reasoning_chars=len(response.reasoning_content or ""),
                tool_call_count=len(response.tool_calls),
                tool_call_names=[call.name for call in response.tool_calls],
                content_state=response.content_state.value,
                reasoning_state=response.reasoning_state.value,
                tool_calls_state=response.tool_calls_state.value,
                prompt_tokens=(
                    response.usage.prompt_tokens
                    if response.usage is not None
                    else None
                ),
                completion_tokens=(
                    response.usage.completion_tokens
                    if response.usage is not None
                    else None
                ),
            )

            if response.finish_reason is FinishReason.TOOL_CALLS:
                # 工具调用必须完整且可解析；不完整时不执行任何部分调用。
                if (
                    response.tool_calls_state is not OutputState.COMPLETE
                    or not response.tool_calls
                ):
                    self._record_terminal_marker(response)
                    return AgentRunResult(
                        response=response,
                        iterations=iteration,
                        completed=False,
                        notice="模型返回了不完整的 Tool Call，未执行任何工具",
                        conversation_id=self.tool_context.conversation_id,
                        task_id=self.tool_context.task_id,
                    )
                self.message_manager.add_assistant(
                    content=response.content or None,
                    reasoning_content=response.reasoning_content,
                    tool_calls=response.tool_calls,
                    turn_finish_reason=response.finish_reason.value,
                    provider_metadata=_terminal_provider_metadata(response),
                )
                for call in response.tool_calls:
                    # 逐个执行并在每次返回后立即回填 Tool Result，保持配对顺序。
                    self.logger.debug(
                        "tool_call_started",
                        tool_name=call.name,
                        tool_call_id=call.id,
                        argument_keys=sorted(call.arguments),
                    )
                    result = self.tool_executor.execute(
                        call,
                        self.tool_context,
                    )
                    self.logger.debug(
                        "tool_call_finished",
                        tool_name=call.name,
                        tool_call_id=call.id,
                        execution_id=result.execution_id,
                        success=result.success,
                        error_code=result.error_code,
                        result_chars=len(result.content),
                    )
                    self.message_manager.add_tool_result(
                        call.id,
                        result.model_content(),
                    )
                continue

            if response.finish_reason is FinishReason.STOP:
                # 正常 stop 但正文不完整时，不把它当成可复用历史。
                if response.content_state is not OutputState.COMPLETE:
                    self._record_terminal_marker(response)
                    return self._incomplete_result(
                        response=response,
                        iteration=iteration,
                        notice="模型输出未完整结束，本轮内容未作为完整历史保存",
                    )
                self.message_manager.add_assistant(
                    content=response.content,
                    reasoning_content=response.reasoning_content,
                    turn_finish_reason=response.finish_reason.value,
                    provider_metadata=_terminal_provider_metadata(response),
                )
                return AgentRunResult(
                    response=response,
                    iterations=iteration,
                    completed=True,
                    conversation_id=self.tool_context.conversation_id,
                    task_id=self.tool_context.task_id,
                )

            if response.finish_reason is FinishReason.LENGTH:
                # LENGTH 保留已生成文本，但标记 continuation_only/truncated。
                has_content = bool(response.content)
                self.message_manager.add_assistant(
                    content=response.content or None,
                    context_policy=(
                        MessageContextPolicy.CONTINUATION_ONLY
                        if has_content
                        else MessageContextPolicy.OMIT
                    ),
                    truncated=True,
                    turn_finish_reason=response.finish_reason.value,
                    provider_metadata=_terminal_provider_metadata(response),
                )
                return self._incomplete_result(
                    response=response,
                    iteration=iteration,
                    notice=_finish_reason_notice(response),
                )

            self._record_terminal_marker(response)
            return AgentRunResult(
                response=response,
                iterations=iteration,
                completed=False,
                notice=_finish_reason_notice(response),
                conversation_id=self.tool_context.conversation_id,
                task_id=self.tool_context.task_id,
            )

        raise AgentError(f"超过最大循环次数: {self.max_iterations}")

    def _complete_with_context_retry(
        self,
        base_request: ModelRequest,
    ) -> ModelResponse:
        """在上下文超窗时最多再裁剪一次并重试模型请求。

        只有响应没有产生正文/推理内容时才允许该内部重试；已经输出的内容
        不再重放，防止用户看到重复片段。
        """
        attempts = 2 if self.context_manager is not None else 1
        response: ModelResponse | None = None
        for attempt in range(attempts):
            self._ensure_task_active()
            request, budget, counter, omitted_units = (
                self._prepare_model_request(
                    base_request,
                    force_drop_units=attempt,
                )
            )
            if attempt > 0 and omitted_units == 0:
                # 没有更多可裁剪单元时，直接返回上一轮的明确错误结果。
                assert response is not None
                return response
            response = self._call_model(
                request,
                budget=budget,
                counter=counter,
            )
            if (
                response.finish_reason
                is not FinishReason.CONTEXT_LENGTH_EXCEEDED
                or attempt + 1 >= attempts
                or response.content
                or response.reasoning_content
            ):
                return response
        assert response is not None
        return response

    def _call_model(
        self,
        request: ModelRequest,
        *,
        budget: RequestTokenBudget | None,
        counter: TokenCounter | None,
    ) -> ModelResponse:
        """调用模型并按 ModelRetryPolicy 控制有限重试。"""
        for attempt in range(self.model_retry.max_attempts):
            remaining = self._ensure_task_active()
            emitted_output = False
            self.logger.debug(
                "model_request_started",
                attempt=attempt + 1,
                model_id=self.adapter.config.config_id,
                message_count=len(request.messages),
                tool_count=len(request.tools),
                streaming=self.on_delta is not None,
                timeout_seconds=remaining,
            )

            def on_delta(delta) -> None:
                """记录是否已输出片段，再转交上层流式回调。"""
                nonlocal emitted_output
                # 一旦收到任何增量，后续模型错误就不再自动重试。
                emitted_output = True
                if self.on_delta is not None:
                    self.on_delta(delta)

            callback = on_delta if self.on_delta is not None else None
            try:
                response = self.adapter.complete(
                    request,
                    on_delta=callback,
                    timeout_seconds=remaining,
                )
            except ModelCallError as error:
                self.logger.debug(
                    "model_call_failed",
                    attempt=attempt + 1,
                    error_category=error.category.value,
                    retryable=error.retryable,
                    retry_after=error.retry_after,
                    emitted_output=emitted_output,
                )
                if (
                    attempt + 1 >= self.model_retry.max_attempts
                    or not self.model_retry.should_retry(
                        error,
                        emitted_output=emitted_output,
                    )
                ):
                    self._record_model_call_failure(
                        error,
                    )
                    raise
                delay = self.model_retry.delay_for(
                    error,
                    failed_attempt=attempt,
                )
                if remaining is not None and delay >= remaining:
                    # 退避时间本身已经耗尽任务预算时，不再无意义等待。
                    raise TaskTimeoutError(
                        "模型重试等待将超过任务总时间预算"
                    ) from error
                self.logger.warning(
                    "model_call_retry",
                    error_category=error.category.value,
                    failed_attempt=attempt + 1,
                    delay_seconds=delay,
                )
                self._sleep(delay)
                continue

            if (
                counter is not None
                and budget is not None
                and response.usage is not None
            ):
                # 用供应商实际 usage 校准本地 tokenizer，供后续预算估算使用。
                counter.record_usage(
                    self.adapter.config.config_id,
                    estimated_input_tokens=budget.estimated_input_tokens,
                    usage=response.usage,
                )
            return response
        raise AssertionError("模型重试循环不应无返回")

    def _ensure_task_active(self) -> float | None:
        """在每次模型或工具边界检查取消/截止时间，返回剩余秒数。"""
        budget = self.tool_context.task_budget
        if budget is None:
            return None
        if budget.is_cancelled:
            raise TaskCancelledError("任务已取消")
        remaining = budget.remaining_seconds(now=self._clock())
        if remaining is not None and remaining <= 0:
            raise TaskTimeoutError("任务超过总时间预算")
        return remaining

    def _prepare_model_request(
        self,
        base_request: ModelRequest,
        *,
        force_drop_units: int,
    ) -> tuple[
        ModelRequest,
        RequestTokenBudget | None,
        TokenCounter | None,
        int,
    ]:
        """准备满足上下文窗口的最终 ModelRequest，并返回预算元数据。"""
        budget = None
        counter = self.token_counter
        if self.context_manager is not None:
            prepared = self.context_manager.prepare_request(
                self.adapter.config.config_id,
                base_request,
                force_drop_units=force_drop_units,
            )
            self.logger.debug(
                "context_prepared",
                model_id=self.adapter.config.config_id,
                input_messages=len(base_request.messages),
                prepared_messages=len(prepared.request.messages),
                omitted_units=prepared.omitted_units,
                force_drop_units=force_drop_units,
                has_summary=any(
                    message.name == "context_summary"
                    for message in prepared.request.messages
                ),
                estimated_input_tokens=(
                    prepared.budget.estimated_input_tokens
                ),
                output_reserve_tokens=(
                    prepared.budget.output_reserve_tokens
                ),
                total_tokens=prepared.budget.total_tokens,
                context_window=prepared.budget.context_window,
                exact_tokenizer=prepared.budget.exact,
            )
            return (
                prepared.request,
                prepared.budget,
                self.context_manager.token_counter,
                prepared.omitted_units,
            )
        request = base_request
        if counter is not None:
            budget = counter.estimate_request(
                self.adapter.config.config_id,
                request,
            )
            if not budget.fits:
                # 没有 ContextManager 时不能安全裁剪，超预算必须 fail closed。
                raise AgentError(
                    "模型请求超过上下文预算: "
                    f"required={budget.total_tokens}, "
                    f"limit={budget.context_window}"
                )
        return request, budget, counter, 0

    def _record_terminal_marker(self, response: ModelResponse) -> None:
        """记录不进入上下文的终止标记，以保留审计信息而不污染对话。"""
        self.message_manager.add_assistant(
            content=None,
            context_policy=MessageContextPolicy.OMIT,
            truncated=response.truncated,
            turn_finish_reason=response.finish_reason.value,
            provider_metadata=_terminal_provider_metadata(response),
        )

    def _record_model_call_failure(
        self,
        error: ModelCallError,
    ) -> None:
        """记录模型调用失败分类；失败轮次不对后续请求回放。"""
        self.message_manager.add_assistant(
            content=None,
            context_policy=MessageContextPolicy.OMIT,
            turn_finish_reason=f"error:{error.category.value}",
        )

    def _incomplete_result(
        self,
        *,
        response: ModelResponse,
        iteration: int,
        notice: str,
    ) -> AgentRunResult:
        """构造非正常完成但仍可展示部分结果的返回值。"""
        return AgentRunResult(
            response=response,
            iterations=iteration,
            completed=False,
            notice=notice,
            conversation_id=self.tool_context.conversation_id,
            task_id=self.tool_context.task_id,
        )


def _terminal_provider_metadata(
    response: ModelResponse,
) -> dict[str, object]:
    """提取只用于审计的供应商终止元数据。"""
    if response.raw_finish_reason is None:
        return {}
    return {"raw_finish_reason": response.raw_finish_reason}


def _finish_reason_notice(response: ModelResponse) -> str:
    """把统一终止原因转换为面向用户的中文提示。"""
    reason = response.finish_reason
    if reason is FinishReason.LENGTH:
        return "模型输出达到长度上限，可发送“继续”延续本轮输出"
    if reason is FinishReason.CONTEXT_LENGTH_EXCEEDED:
        return "上下文超过模型窗口，请缩短输入或开启新会话"
    if reason is FinishReason.CONTENT_FILTER:
        return "本轮被上游安全策略拦截，请修改输入或切换模型后重试"
    if reason is FinishReason.RESOURCE_EXHAUSTED:
        return "上游模型资源暂时不足，请稍后重试或切换模型"
    if reason is FinishReason.CANCELLED_BY_USER:
        return "已停止生成"
    if reason is FinishReason.ABORTED_UPSTREAM:
        return "模型响应在上游异常中断，请稍后重试"
    if reason is FinishReason.UNKNOWN:
        raw = response.raw_finish_reason or "<missing>"
        return f"模型返回未识别的结束状态: {raw}"
    return f"模型调用未正常完成: {reason.value}"


def _cancelled_response() -> ModelResponse:
    """构造本地取消时的空响应，避免把上游中止误判为正常完成。"""
    return ModelResponse(
        content="",
        reasoning_content=None,
        tool_calls=(),
        finish_reason=FinishReason.CANCELLED_BY_USER,
        raw_finish_reason="local_cancelled",
        content_state=OutputState.ABSENT,
        reasoning_state=OutputState.ABSENT,
        tool_calls_state=OutputState.ABSENT,
        usage=None,
    )
