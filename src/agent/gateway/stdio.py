"""通过 stdin/stdout 提供本地 JSON-RPC Gateway 的进程入口。

stdout 只允许输出一行一个 JSON-RPC 消息；所有人类日志必须写 stderr。
Node.js TUI、Tauri 或 Electron 可以把本模块作为 sidecar 子进程启动。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TextIO

from agent.runtime import AgentRuntime
from agent.utils.exceptions import AgentError
from agent.utils.process import PROCESS_NAME, set_process_identity

from .approvals import GatewayApprovalManager
from .protocol import (
    PARSE_ERROR,
    JsonObject,
    error_response,
    notification,
)
from .server import GatewaySession

MessageWriter = Callable[[JsonObject], None]


def main(
    argv: Sequence[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """启动 stdio Gateway，直到前端关闭输入或请求 shutdown。"""
    parser = _build_parser()
    parser.parse_args(argv)
    set_process_identity(PROCESS_NAME)

    input_stream = sys.stdin if stdin is None else stdin
    output_stream = sys.stdout if stdout is None else stdout
    output_lock = threading.Lock()

    def send_message(message: JsonObject) -> None:
        """在线程安全条件下输出一行紧凑 JSON。"""
        line = json.dumps(
            message,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        with output_lock:
            output_stream.write(line + "\n")
            output_stream.flush()

    def emit_event(
        method: str,
        params: Mapping[str, Any],
    ) -> None:
        """把运行事件包装成 JSON-RPC notification。"""
        send_message(notification(method, params))

    approval_manager = GatewayApprovalManager(emit_event)
    try:
        runtime = AgentRuntime.from_config(
            approval_manager=approval_manager,
        )
    except (AgentError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    session = GatewaySession(
        runtime,
        send_message,
        approval_manager=approval_manager,
    )
    try:
        session.emit_ready()
        for line in input_stream:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                send_message(
                    error_response(
                        None,
                        PARSE_ERROR,
                        f"JSON 解析失败: {exc.msg}",
                    )
                )
                continue
            session.handle_message(message)
            if session.shutdown_requested:
                break
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        session.close()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    """构造 Gateway 进程参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="razor-agent-gateway",
        description="运行本地 JSON-RPC Gateway sidecar",
    )
    parser.add_argument(
        "--stdio",
        action="store_true",
        help="使用 stdin/stdout 传输（当前唯一且默认的传输方式）",
    )
    return parser


if __name__ == "__main__":
    raise SystemExit(main())
