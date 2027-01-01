"""Razor Agent 本地 Gateway 后端。

Gateway 为 Node.js TUI、Tauri/Electron GUI 等跨语言前端提供 JSON-RPC
边界；它不是 Web 服务，默认通过 stdio sidecar 与本机前端通信。
"""

from .server import GatewaySession

__all__ = ["GatewaySession"]
