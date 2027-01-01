"""本地进程内的 Python 入口层。

当前仅包含直接调用 `AgentRuntime` 的 CLI；Node TUI 和 Tauri/Electron GUI
属于外部客户端，统一通过 `agent.gateway` 接入，不放在本包内。
"""
