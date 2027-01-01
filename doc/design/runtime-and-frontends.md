# 共享运行时与前端适配设计

> 状态：详细设计 `v1.0.0`  
> 日期：`2027-01-01`  
> 上级基线：[ARCHITECT.md](../../ARCHITECT.md)

## 1. 目标

项目最终提供 CLI、TUI 和 GUI 三种前端，但三者必须共享同一套 Agent 能力：

- 模型 Adapter 和模型选择；
- 上下文预算、裁剪和摘要；
- Tool Executor、Security、审批、审计和 Sandbox；
- SQLite 会话、消息和执行恢复；
- 终止原因、错误分类、流式增量和取消。

前端只决定“如何输入、如何展示、如何询问用户审批”，不得复制或绕过
Agent Core 和安全链路。当前只实现 CLI，TUI/GUI 仅保留接入边界。

## 2. 模块分层

```text
frontends/cli.py（当前）
frontends/tui.py   （后续）
frontends/gui.py   （后续）
        |
        v
AgentRuntime（runtime.py）
        |
        v
ApplicationContainer（bootstrap.py）
        |
        v
AgentLoop + ToolExecutor + Security + Sandbox + Storage
```

### 2.1 `runtime.py`

`AgentRuntime` 是前端无关的同步 API：

- `from_config(...)`：加载环境变量并构建完整应用；
- `run_turn(...)`：执行一次用户输入并返回 `AgentRunResult`；
- `new_conversation_id()`：为多轮会话提前创建 ID；
- `read_messages(...)`：读取持久化历史供界面恢复；
- `model_ids()`、`skill_names()` 和 `config`：提供只读配置/选择项视图；
- `close()` / 上下文管理器：释放数据库、代理和实例锁。

`run_turn` 支持：

- `on_delta`：接收流式正文和 reasoning 增量；
- `requested_skills`：前端显式选择 Skill；
- `model_id`：本次请求使用的模型配置；
- `conversation_id`：复用同一持久化会话；
- `cancellation`：前端可通过 `CancellationToken` 停止当前任务。

运行时本身不打印内容，不解析命令行参数，不创建 TUI/GUI 窗口，也不决定
前端如何展示错误或审批提示。

### 2.2 `frontends/cli.py`

CLI 负责：

- 解析 `razor-agent` 参数；
- 单次请求与多轮 REPL；
- 把流式增量写到标准输出；
- 把错误和终止提示转换为终端文案；
- 构造 `ConsoleApprovalManager` 并注入运行时；
- 把 `AgentRunResult` 映射为进程退出码。

CLI 不再直接调用 `build_application`、`ApplicationContainer.create_agent`
或 `AgentLoop`。

### 2.3 `main.py`

`main.py` 只保留旧导入路径和 `python -m agent.main` 兼容性。新代码必须从
`agent.runtime` 或 `agent.frontends.*` 导入。

## 3. 前端协作契约

### 3.1 审批

审批器在 `AgentRuntime.from_config(approval_manager=...)` 时注入：

- CLI 使用 `ConsoleApprovalManager`；
- 后续 TUI 可使用模态确认组件；
- 后续 GUI 可使用对话框或通知中心。

审批器只决定 APPROVED/REJECTED/EXPIRED；审批绑定、指纹、单次消费和审计
仍由 SecurityManager、ApprovalRepository 和 ToolExecutor 控制。

### 3.2 流式输出

前端通过 `on_delta` 接收 `StreamDelta`。运行时不在内部累积终端格式，
也不决定是否显示 reasoning；显示策略属于前端。

最终 `AgentRunResult` 仍包含完整响应、终止原因、notices 和 task ID，
便于界面在流式结束后对齐状态。

### 3.3 会话

前端可以调用 `new_conversation_id()` 创建 ID，再在每次 `run_turn` 中传入。
同一 ID 的历史会从 SQLite 恢复并继续追加。会话展示和选择器属于前端，
历史一致性由 MessageManager 和 MessageRepository 保证。

### 3.4 取消和线程

`AgentRuntime.run_turn` 当前是同步 API。GUI/TUI 如需保持界面响应，应在
工作线程中调用；取消时调用传入的 `CancellationToken.cancel()`。
运行时不会擅自创建 GUI 事件循环。

## 4. 后续 TUI/GUI 接入原则

- 不新增第二套 AgentLoop；
- 不直接调用工具 handler、SandboxRunner 或 SecurityManager；
- 不读取或改写数据库内部表结构，使用 Runtime 和 Repository 接口；
- 通过注入 ApprovalManager 实现各自审批界面；
- 通过 `on_delta` 和 `AgentRunResult` 驱动界面状态；
- 如需工具执行进度、审批等待、任务阶段等富事件，再在共享层增加前端无关
  的事件协议，不能把 Tk/Qt/终端对象传入 Agent Core。

## 5. 测试边界

- `tests/test_runtime.py`：多轮会话、取消令牌、关闭后拒绝调用；
- `tests/test_main.py`：CLI 输出渲染、REPL 行为和旧入口兼容；
- `tests/test_process_identity.py`：命令名、进程名和线程名；
- 后续 TUI/GUI 测试只验证适配层，并共享同一批 Runtime/Core 测试。
