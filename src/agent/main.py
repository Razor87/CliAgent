from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from uuid import uuid4

from dotenv import load_dotenv

from agent.adapters.base import DeltaCallback
from agent.bootstrap import ApplicationContainer, build_application
from agent.core.agent_loop import AgentRunResult
from agent.domain.common import Capability, StreamDelta
from agent.domain.response import FinishReason, ModelCallError
from agent.security.approval import ConsoleApprovalManager
from agent.utils.exceptions import AgentError
from agent.utils.logger import get_logger

OutputWriter = Callable[[str], None]


def _stdout_write(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


class _OutputPrinter:
    def __init__(
        self,
        *,
        show_reasoning: bool,
        write_fn: OutputWriter,
    ) -> None:
        self.show_reasoning = show_reasoning
        self.write_fn = write_fn
        self.streamed_content = False
        self.reasoning_started = False
        self.content_started = False

    def on_delta(self, delta: StreamDelta) -> None:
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
        response = result.response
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
    application: ApplicationContainer,
    model_id: str | None = None,
    conversation_id: str | None = None,
    requested_skills: tuple[str, ...] = (),
    on_delta: DeltaCallback | None = None,
) -> AgentRunResult:
    conversation_id = conversation_id or str(uuid4())
    agent = application.create_agent(
        model_id=model_id,
        conversation_id=conversation_id,
        requested_skills=requested_skills,
        on_delta=on_delta,
    )
    result = agent.run(prompt)
    get_logger("agent.cli").bind_context(
        conversation_id=conversation_id,
        task_id=result.task_id,
        trace_id=agent.tool_context.trace_id,
    ).debug(
        "cli_request_completed",
        iterations=result.iterations,
        completed=result.completed,
        finish_reason=result.response.finish_reason.value,
        has_notice=result.notice is not None,
    )
    return result


def _model_streaming_enabled(
    application: ApplicationContainer,
    *,
    model_id: str | None,
    no_stream: bool,
) -> bool:
    if no_stream:
        return False
    selected = model_id or application.config.settings.default_model
    model_config = application.config.models.get(selected)
    return (
        model_config is not None
        and Capability.STREAMING in model_config.configured_capabilities
    )


def run_chat(
    *,
    application: ApplicationContainer,
    model_id: str | None = None,
    conversation_id: str | None = None,
    requested_skills: tuple[str, ...] = (),
    show_reasoning: bool = False,
    streaming: bool = True,
    input_fn: Callable[[str], str] = input,
    write_fn: OutputWriter = _stdout_write,
) -> int:
    conversation_id = conversation_id or str(uuid4())
    logger = get_logger(
        "agent.cli",
        conversation_id=conversation_id,
        mode="chat",
    )
    logger.debug("chat_started", initial_history_available=True)
    write_fn(f"Conversation: {conversation_id}\n")
    write_fn("输入 /exit 或 /quit 结束。\n")
    while True:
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
                application=application,
                model_id=model_id,
                conversation_id=conversation_id,
                requested_skills=requested_skills,
                on_delta=printer.on_delta if streaming else None,
            )
        except (AgentError, ModelCallError, ValueError) as exc:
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
    parser = argparse.ArgumentParser(
        prog="agent",
        description="运行 Multi-Model Agent",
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
    load_dotenv()
    args = _build_parser().parse_args(argv)

    try:
        application = build_application(
            approval_manager=ConsoleApprovalManager(),
            log_level_override="DEBUG" if args.debug else None,
        )
    except (AgentError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    streaming = _model_streaming_enabled(
        application,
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
        or application.config.settings.default_model,
        streaming=streaming,
        show_reasoning=args.show_reasoning,
        skill_count=len(args.skills),
        prompt_chars=len(args.prompt),
    )
    if args.chat:
        try:
            return run_chat(
                application=application,
                model_id=args.model_id,
                conversation_id=args.conversation_id,
                requested_skills=tuple(args.skills),
                show_reasoning=args.show_reasoning,
                streaming=streaming,
            )
        finally:
            application.close()

    printer = _OutputPrinter(
        show_reasoning=args.show_reasoning,
        write_fn=_stdout_write,
    )
    try:
        result = run_once(
            args.prompt,
            application=application,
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
        application.close()
    printer.render_result(result, streaming=streaming)
    return 0 if result.completed else 2


if __name__ == "__main__":
    raise SystemExit(main())
