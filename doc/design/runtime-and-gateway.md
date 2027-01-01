# 共享运行时、Gateway 与多前端适配设计

> 状态：详细设计 `v1.1.0`
> 日期：`2027-01-01`
> 上级基线：[ARCHITECT.md](../../ARCHITECT.md)

## 1. 目标

Razor Agent 需要同时支持：

- Python CLI：直接调用共享 `AgentRuntime`；
- Node.js/TypeScript TUI：作为外部客户端，通过本地 Gateway 间接调用运行时；
- Tauri 或 Electron GUI：作为桌面客户端，通过同一本地 Gateway 调用运行时；
- 后续 Web/远程客户端：如确有需求，再在 Gateway 外增加显式网络传输层。

所有前端共享同一套模型、上下文、工具、安全、沙箱和存储能力。Gateway 不是
第二套 Agent 实现，也不是默认意义上的 Web 后端；它是本地跨语言协议适配层。

## 2. 总体结构

```text
Python CLI
    │
    └── AgentRuntime（进程内直接调用）

Node.js TUI ──┐
              │ newline-delimited JSON-RPC over stdio
Tauri/Electron┘
              │
              v
razor-agent-gateway --stdio
              │
              v
AgentRuntime
              │
              v
AgentLoop + Tools + Security + Sandbox + Storage
```

当前已经实现：

- `src/agent/runtime.py`：前端无关的共享运行时；
- `src/agent/entrypoints/cli.py`：Python CLI；
- `src/agent/gateway/`：本地 JSON-RPC Gateway、审批桥接和 stdio 入口；
- `src/agent/main.py`：旧入口兼容转发。

当前未实现：

- `ui-tui/`：Node.js/TypeScript TUI；
- `ui-gui/`：Tauri/Electron 桌面 GUI；
- WebSocket、HTTP 或远程网关。

## 3. AgentRuntime

`AgentRuntime` 是共享运行时的唯一 Python API：

- `from_config(...)`：加载环境变量、构建 ApplicationContainer；
- `run_turn(...)`：执行一次用户输入并返回 `AgentRunResult`；
- `new_conversation_id()`：创建显式会话 ID；
- `read_messages(conversation_id)`：读取历史消息；
- `model_ids()`、`skill_names()`、`config`：提供只读选择项和配置；
- `close()` / 上下文管理器：释放数据库、代理和实例锁。

`run_turn` 支持：

- `on_delta`：流式正文和 reasoning 回调；
- `requested_skills`：显式启用 Skill；
- `model_id`：模型选择；
- `conversation_id`：多轮历史复用；
- `cancellation`：前端主动取消令牌。

运行时是同步 API。TUI/GUI 在工作线程中等待或消费事件，不能阻塞界面事件循环；
未来需要异步调度时，应由独立调度层包装，不把 Tk/Qt/终端对象传入 Agent Core。

## 4. Gateway 后端

### 4.1 模块结构

| 文件 | 职责 |
| --- | --- |
| `gateway/protocol.py` | JSON-RPC 2.0 消息构造、错误码和领域对象序列化 |
| `gateway/server.py` | 方法分发、活动 turn 管理、运行线程和事件转发 |
| `gateway/approvals.py` | 把同步审批接口桥接为前端 `approval.request` / `approval.resolve` |
| `gateway/stdio.py` | 标准输入输出 sidecar 进程入口 |

### 4.2 传输与进程语义

- 默认传输：stdin/stdout 上的换行分隔 JSON-RPC 2.0；
- stdout 只能包含协议消息，所有日志和诊断写 stderr；
- 首条消息为 `gateway.ready` 握手事件；
- 前端通过子进程 stdin 发送请求，通过 stdout 读取响应和事件；
- 输入 EOF、BrokenPipe 或 `gateway.shutdown` 时关闭运行时并退出进程；
- 默认不监听 HTTP 端口，不暴露网络接口。

启动命令：

```bash
razor-agent-gateway --stdio
```

### 4.3 RPC 方法

| 方法 | 说明 |
| --- | --- |
| `gateway.ping` | 健康检查 |
| `gateway.shutdown` | 请求 gateway 正常退出 |
| `runtime.models` | 列出模型配置 ID |
| `runtime.skills` | 列出可用 Skill |
| `runtime.messages` | 按 `conversation_id` 读取历史消息 |
| `runtime.run` | 接受一轮用户输入并立即返回 `turn_id` |
| `runtime.cancel` | 按 `turn_id` 或 `conversation_id` 取消活动 turn |
| `approval.resolve` | 前端返回 approved / rejected / expired |

`runtime.run` 是异步轮次：RPC response 只表示“已接受”，最终结果通过
`turn.completed` 或 `turn.failed` 事件返回。

### 4.4 事件

| 事件 | 说明 |
| --- | --- |
| `gateway.ready` | 协议版本、进程 ID、模型和 Skill 列表 |
| `turn.delta` | 正文或 reasoning 增量 |
| `turn.completed` | 完整 `AgentRunResult` |
| `turn.failed` | 脱敏后的错误类型、错误分类和消息 |
| `approval.request` | 当前操作的工具、动作、资源和审批期限 |

### 4.5 并发与取消

- 每个 Gateway 会话一次只允许一个活动 turn；并发 `runtime.run` 返回明确的
  `TURN_IN_PROGRESS` 错误；
- `runtime.run` 的工作在单线程执行器中运行，主读线程继续接收取消、审批和
  查询请求；
- `runtime.cancel` 设置 `CancellationToken`，取消在 AgentLoop 的下一个安全
  边界检查点生效；
- 超时、模型请求无法即时中断等行为仍遵守 AgentRuntime 的截止时间约束。

## 5. 审批桥接

ToolExecutor 仍同步调用 `ApprovalManager.request_approval`：

1. GatewayApprovalManager 发送 `approval.request` 事件；
2. Node/GUI 展示审批界面并调用 `approval.resolve`；
3. Gateway 唤醒等待线程并返回 APPROVED、REJECTED 或 EXPIRED；
4. ToolExecutor 继续执行自己的审批消费、绑定校验、审计和授权检查。

Gateway 不绕过 Security Manager，也不能把一次批准复用到其他 turn 或 execution。

## 6. 外部前端接入

### 6.1 Node.js TUI

后续 TUI 使用 Node.js/TypeScript 开发：

- 通过 `child_process.spawn` 启动 `razor-agent-gateway --stdio`；
- 按行解析 stdout JSON-RPC；
- 通过 stdin 发送方法请求和审批回复；
- 使用 `turn.delta` 更新终端界面；
- 退出时发送 `gateway.shutdown` 或关闭 stdin。

### 6.2 Tauri GUI

- Tauri 使用 sidecar 配置启动 Python gateway；
- 开发阶段可运行 `uv run razor-agent-gateway --stdio`；
- 发布阶段需把 Python 运行时/gateway 打包成可执行 sidecar 或随应用携带环境；
- Gateway stdout 仍是纯 JSON-RPC，UI 不直接读取数据库。

### 6.3 Electron GUI

- Electron 主进程通过 `child_process.spawn` 启动 gateway；
- 发布时通过 `extraResources` 携带 Python 环境或打包后的 sidecar；
- renderer 不直接访问 gateway 管道，由主进程桥接 IPC，避免渲染进程获得进程权限。

## 7. 单实例与后续多客户端

当前 SQLite 和 `InstanceLock` 保证一个数据目录只有一个 AgentRuntime：

- 初期 sidecar 模式：每个 TUI/GUI 进程自带一个 gateway 子进程；
- CLI 仍直接使用 AgentRuntime；
- 同一 `data_dir` 下不可同时启动多个 runtime，否则实例锁会失败关闭；
- 需要同时打开 CLI、TUI、GUI 时，后续应增加一个常驻本地 daemon：
  TUI/GUI/CLI 通过 Unix Domain Socket、Windows Named Pipe 或 WebSocket 连接；
- 远程/Web 客户端必须额外增加认证、授权、TLS 和网络访问控制，不能直接暴露
  当前 stdio Gateway。

## 8. 测试

- `tests/test_runtime.py`：多轮会话、取消和关闭后拒绝调用；
- `tests/test_gateway.py`：握手、RPC 查询、流式事件、完成/失败、取消、未知方法、
  审批桥接；
- `tests/test_main.py`：旧 CLI 入口兼容；
- `tests/test_process_identity.py`：命令名、进程名和线程名。
