"""旧命令行入口的兼容转发层。

实际 CLI 实现位于 `agent.entrypoints.cli`，本文件保留旧导入路径和
`python -m agent.main` 的兼容性。新前端代码应直接使用
`agent.runtime.AgentRuntime`，不要依赖本模块。
"""

from __future__ import annotations

from agent.entrypoints.cli import (
    OutputWriter,
    _OutputPrinter,
    _build_parser,
    _model_streaming_enabled,
    main,
    run_chat,
    run_once,
)

__all__ = [
    "OutputWriter",
    "_OutputPrinter",
    "_build_parser",
    "_model_streaming_enabled",
    "main",
    "run_chat",
    "run_once",
]


if __name__ == "__main__":
    raise SystemExit(main())
