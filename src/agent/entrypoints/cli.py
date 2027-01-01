"""Razor Agent 的 Python CLI 入口与交互式 REPL。

本模块只负责 CLI 层的事情：解析参数、选择单次请求或多轮会话、把 Agent
产生的流式片段写到终端，并把最终结果映射为进程退出码。

模型、安全、沙箱和会话历史全部由 `AgentRuntime` 提供。本模块不直接操作
Agent Core；TUI 和 GUI 后续也通过同一个运行时接入，只替换输入输出与审批
展示方式。CLI 启动时显式设置进程标题和当前线程名为 `razor-agent`。为避免
测试污染真实终端，输出函数支持注入。
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence

from agent.adapters.base import DeltaCallback
from agent.bootstrap import ApplicationContainer
from agent.core.agent_loop import AgentRunResult
from agent.domain.common import Capability, StreamDelta
from agent.domain.response import FinishReason, ModelCallError
from agent.runtime import AgentRuntime
from agent.security.approval import ConsoleApprovalManager
from agent.utils.exceptions import AgentError
from agent.utils.logger import get_logger
from agent.utils.process import (
    PROCESS_NAME,
    set_process_title,
    set_thread_name,
)

OutputWriter = Callable[[str], None]


def _stdout_write(text: str) -> None:
    """把文本立即写入标准输出，确保流式片段不会被缓冲到进程结束。"""
    sys.stdout.write(text)
    sys.stdout.flush()


def _set_cli_process_identity() -> None:
    """设置当前 CLI 进程标题和主线程名称。

    进程标题影响 `ps/top/htop`；线程名称影响调试器、性能分析器和当前
    Python 线程。两者都是尽力而为，即使平台不支持也不会阻止 CLI 启动。
    """
    set_process_title(PROCESS_NAME)
    set_thread_name(PROCESS_NAME)


class _OutputPrinter:
    """把 Agent 的增量片段和最终结果转换成终端输出。

    流式输出时，正文可能已经实时写在终端；因此最终渲染阶段必须记录
    `streamed_content`，避免同一份回答再打印一次。该对象是单次请求
    专用的，不应跨任务复用，否则前一轮的输出状态会污染下一轮。
    """

    def __init__(
        self,
        *,
        show_reasoning: bool,
        write_fn: OutputWriter,
    ) -> None:
        """初始化一次请求的输出状态；所有状态只对当前请求有效。"""
        self.show_reasoning = show_reasoning
        self.write_fn = write_fn
        self.streamed_content = False
        self.reasoning_started = False
        self.content_started = False

    def on_delta(self, delta: StreamDelta) -> None:
        """处理模型返回的一个流式片段。

        reasoning 与正文分开显示；如果同一条片段同时包含两者，则先写
        reasoning，再在正文开始前补一个空行。是否展示 reasoning 由 CLI
        参数控制，职责上不属于模型适配器。
        """
        if delta.reasoning_content and self.show_reasoning:
            if not self.reasoning_started:
                self.write_fn("[reasoning]\n")
                self.reasoning_started = True
            self.write_fn(delta.reasoning_content)
        if delta.content:
            if self.reasoning_started and not self.content_started:
                self.write_fn("\n\n")
            self.write_fn(delta.content)
            self.content_started = True
            self.streamed_content = True

    def render_result(
        self,
        result: AgentRunResult,
        *,
        streaming: bool,
    ) -> None:
        """在请求结束后补齐终端输出。

        正常完成和流式响应通常已在 `on_delta` 中输出正文；这里只补充
        reasoning、终止提示和必要的兜底展示，避免重复内容。被用户取消
        或达到长度上限时，允许展示已有 partial content。
        """
        response = result.response
        # 非流式模式下，正文会等到完整响应后再一次性输出。
        if (
            not streaming
            and self.show_reasoning
            and response.reasoning_content
        ):
            self.write_fn(
                f"[reasoning]\n{response.reasoning_content}\n\n"
            )
        if result.notice:
            if self.streamed_content:
                self.write_fn("\n")
            self.write_fn(f"{result.notice}\n")
        # 只有正常完成或明确允许部分输出的终止原因，才把正文视为可展示结果。
        may_show_partial = response.finish_reason in {
            FinishReason.LENGTH,
            FinishReason.CANCELLED_BY_USER,
        }
        if (
            response.content
            and not self.streamed_content
            and (result.completed or may_show_partial)
        ):
            self.write_fn(f"{response.content}\n")
        elif (
            not response.content
            and not self.streamed_content
            and result.completed
        ):
            self.write_fn(f"[finish_reason={response.finish_reason.value}]\n")


def run_once(
    prompt: str,
    *,
    runtime: AgentRuntime | None = None,
    application: ApplicationContainer | None = None,
    model_id: str | None = None,
    conversation_id: str | None = None,
    requested_skills: tuple[str, ...] = (),
    on_delta: DeltaCallback | None = None,
) -> AgentRunResult:
    """通过共享运行时执行一次 CLI 请求。

    `runtime` 是新前端的标准参数；`application` 仅为旧测试和兼容调用保留。
    两者不能同时传入。CLI 仍负责记录命令层完成事件，运行逻辑完全在
    AgentRuntime 中。
    """
    active_runtime = _resolve_runtime(runtime, application)
    result = active_runtime.run_turn(
        prompt,
        conversation_id=conversation_id,
        model_id=model_id,
        requested_skills=requested_skills,
        on_delta=on_delta,
    )
    get_logger("agent.cli").bind_context(
        conversation_id=result.conversation_id,
        task_id=result.task_id,
    ).debug(
        "cli_request_completed",
        iterations=result.iterations,
        completed=result.completed,
        finish_reason=result.response.finish_reason.value,
        has_notice=result.notice is not None,
    )
    return result


def _resolve_runtime(
    runtime: AgentRuntime | None,
    application: ApplicationContainer | None,
) -> AgentRuntime:
    """解析新旧两种调用方式，并拒绝同时传入两个运行时来源。"""
    if runtime is not None and application is not None:
        raise ValueError("runtime 与 application 不能同时提供")
    if runtime is not None:
        return runtime
    if application is not None:
        return AgentRuntime(application)
    raise ValueError("必须提供 runtime 或 application")


def _model_streaming_enabled(
    runtime: AgentRuntime,
    *,
    model_id: str | None,
    no_stream: bool,
) -> bool:
    """判断当前模型是否启用流式调用。

    `--no-stream` 的优先级最高。否则读取配置中的 default model 或显式
    model ID，并检查其 Adapter 是否声明了 STREAMING 能力；未知模型不假定
    支持流式，避免把不兼容协议交给流式分支。
    """
    if no_stream:
        return False
    selected = model_id or runtime.config.settings.default_model
    model_config = runtime.config.models.get(selected)
    return (
        model_config is not None
        and Capability.STREAMING in model_config.configured_capabilities
    )


def run_chat(
    *,
    runtime: AgentRuntime | None = None,
    application: ApplicationContainer | None = None,
    model_id: str | None = None,
    conversation_id: str | None = None,
    requested_skills: tuple[str, ...] = (),
    show_reasoning: bool = False,
    streaming: bool = True,
    input_fn: Callable[[str], str] = input,
    write_fn: OutputWriter = _stdout_write,
) -> int:
    """运行多轮命令行 REPL，返回进程退出码。

    整个 REPL 共享一个 conversation_id，但每一轮都会进入新的 task。
    单轮 Agent 错误会打印错误并继续等待下一轮输入；EOF、Ctrl-C 或退出
    命令则正常结束。这样既保留上下文，也避免一次模型/工具失败终止会话。
    """
    active_runtime = _resolve_runtime(runtime, application)
    conversation_id = (
        conversation_id or active_runtime.new_conversation_id()
    )
    logger = get_logger(
        "agent.cli",
        conversation_id=conversation_id,
        mode="chat",
    )
    logger.debug("chat_started", initial_history_available=True)
    write_fn(f"Conversation: {conversation_id}\n")
    write_fn("输入 /exit 或 /quit 结束。\n")
    while True:
        # 输入阶段单独捕获 EOF 和 Ctrl-C，不把它们当成 Agent 请求错误。
        try:
            prompt = input_fn("You> ")
        except (EOFError, KeyboardInterrupt):
            write_fn("\n")
            return 0
        if prompt.strip().lower() in {"/exit", "/quit", "exit", "quit"}:
            logger.debug("chat_output_exit")
            return 0
        if not prompt.strip():
            continue

        # 每轮使用新的 Printer，避免上一轮的 streaming 状态影响本轮展示。
        printer = _OutputPrinter(
            show_reasoning=show_reasoning,
            write_fn=write_fn,
        )
        write_fn("Agent> ")
        logger.debug(
            "chat_input_received",
            prompt_chars=len(prompt),
            skill_count=len(requested_skills),
        )
        try:
            result = run_once(
                prompt,
                runtime=active_runtime,
                model_id=model_id,
                conversation_id=conversation_id,
                requested_skills=requested_skills,
                on_delta=printer.on_delta if streaming else None,
            )
        except (AgentError, ModelCallError, ValueError) as exc:
            # CLI 只记录异常类型，避免把可能包含敏感内容的异常文本写入日志。
            logger.warning(
                "chat_turn_failed",
                error_type=type(exc).__name__,
            )
            write_fn(f"错误: {exc}\n")
            continue
        printer.render_result(result, streaming=streaming)
        logger.debug(
            "chat_turn_finished",
            iterations=result.iterations,
            completed=result.completed,
            finish_reason=result.response.finish_reason.value,
        )
        write_fn("\n")


def _build_parser() -> argparse.ArgumentParser:
    """构造 `razor-agent` 命令的参数解析器。

    位置参数 prompt 有默认值，因此不传 prompt 也可以进入单次模式。
    `--skill` 使用 append，允许用户重复传入多个 Skill；其余开关均直接
    映射到 CLI 行为或 Application 配置。
    """
    parser = argparse.ArgumentParser(
        prog=PROCESS_NAME,
        description="运行 Razor Agent",
    )
    parser.add_argument(
        "prompt",
        nargs="?",
        default="请用一句话介绍你自己。",
        help="发送给模型的用户输入",
    )
    parser.add_argument(
        "--chat",
        action="store_true",
        help="进入多轮交互模式",
    )
    parser.add_argument(
        "--model",
        dest="model_id",
        default=None,
        help="config/models.yaml 中的模型配置 ID",
    )
    parser.add_argument(
        "--show-reasoning",
        action="store_true",
        help="显示模型返回的 reasoning_content",
    )
    parser.add_argument(
        "--conversation-id",
        default=None,
        help="继续指定会话 ID",
    )
    parser.add_argument(
        "--skill",
        dest="skills",
        action="append",
        default=[],
        help="手动启用指定 Skill，可重复传入",
    )
    parser.add_argument(
        "--no-stream",
        action="store_true",
        help="禁用流式输出",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="以 DEBUG 级别输出结构化调试日志",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """命令行主函数。

    生命周期分为三步：解析参数、创建共享 AgentRuntime、执行单次或 REPL
    模式。运行时必须在 finally 中关闭，以释放数据库、代理和实例锁资源。

    返回值约定：0 表示完成或正常退出，1 表示启动/请求失败，2 表示请求
    被模型 API 或本地安全边界以非正常终止原因结束。
    """
    # 必须在任何终端输出前设置进程标题和当前线程名，便于 ps/top/htop 识别。
    _set_cli_process_identity()
    args = _build_parser().parse_args(argv)

    try:
        runtime = AgentRuntime.from_config(
            approval_manager=ConsoleApprovalManager(),
            log_level_override="DEBUG" if args.debug else None,
        )
    except (AgentError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    streaming = _model_streaming_enabled(
        runtime,
        model_id=args.model_id,
        no_stream=args.no_stream,
    )
    get_logger(
        "agent.cli",
        conversation_id=args.conversation_id,
    ).debug(
        "cli_started",
        mode="chat" if args.chat else "once",
        model_id=args.model_id
        or runtime.config.settings.default_model,
        streaming=streaming,
        show_reasoning=args.show_reasoning,
        skill_count=len(args.skills),
        prompt_chars=len(args.prompt),
    )
    if args.chat:
        # REPL 模式需要整个会话期间保持共享运行时存活。
        try:
            return run_chat(
                runtime=runtime,
                model_id=args.model_id,
                conversation_id=args.conversation_id,
                requested_skills=tuple(args.skills),
                show_reasoning=args.show_reasoning,
                streaming=streaming,
            )
        finally:
            runtime.close()

    printer = _OutputPrinter(
        show_reasoning=args.show_reasoning,
        write_fn=_stdout_write,
    )
    try:
        # 单次模式同样通过共享运行时，确保 CLI/TUI/GUI 使用相同执行边界。
        result = run_once(
            args.prompt,
            runtime=runtime,
            model_id=args.model_id,
            conversation_id=args.conversation_id,
            requested_skills=tuple(args.skills),
            on_delta=printer.on_delta if streaming else None,
        )
    except (AgentError, ModelCallError, ValueError) as exc:
        get_logger("agent.cli").warning(
            "cli_request_failed",
            error_type=type(exc).__name__,
        )
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    finally:
        runtime.close()
    printer.render_result(result, streaming=streaming)
    # 未完成但未抛异常的情况（例如取消、资源不足）用退出码 2 区分。
    return 0 if result.completed else 2


if __name__ == "__main__":
    raise SystemExit(main())
