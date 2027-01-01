# Multi-Model Agent 架构基线

本文档定义项目的稳定架构边界、模块职责、依赖方向、不可违反的架构红线和阶段门禁，是后续实现与演进的上位基线。

模块级实现细节不在本文档中展开，统一维护在 [详细设计文档索引](doc/design/README.md) 中。

## 文档控制

| 项目 | 内容 |
| --- | --- |
| 文档状态 | Frozen Baseline |
| 基线版本 | `v1.2.18` |
| 最后修订 | `2027-01-01` |
| 适用范围 | 模块划分、目录结构、依赖方向、安全边界、阶段门禁和演进规则 |

变更记录：

| 版本 | 日期 | 说明 |
| --- | --- | --- |
| `v1.0.0` | `2026-12-29` | 完成安全、沙箱、执行恢复和阶段门禁整合 |
| `v1.1.0` | `2026-12-29` | 补充多模型协议适配核心契约 |
| `v1.2.0` | `2026-12-29` | 拆分模块详细设计；架构基线只保留结构、依赖、红线和阶段门禁 |
| `v1.2.1` | `2026-12-29` | 补充阶段 3 的 Repository Protocol 和 In-Memory 契约桩 |
| `v1.2.2` | `2026-12-29` | 同步 Skills、审批、流式响应、任务级沙箱和真实 Docker 验证后的测试布局 |
| `v1.2.3` | `2026-12-29` | 补充受控项目镜像构建工具和当前运行能力 |
| `v1.2.4` | `2026-12-29` | 补充隔离副本差异预览、受控应用和 `workspace_write` 能力 |
| `v1.2.5` | `2026-12-29` | 补充基于 Docker internal 网络和受控代理的网络执行能力 |
| `v1.2.6` | `2026-12-29` | 补充多任务沙箱池、LRU/空闲淘汰和活跃会话保护 |
| `v1.2.7` | `2026-12-29` | 补充隔离差异应用预检、备份和失败回滚 |
| `v1.2.8` | `2026-12-29` | 补充多轮交互式 CLI 和持久化会话复用 |
| `v1.2.9` | `2026-12-29` | 补充差异应用持久化 journal 和跨进程崩溃恢复 |
| `v1.2.10` | `2026-12-29` | 补充终止原因分类恢复、上下文留存策略和审计关联字段 |
| `v1.2.11` | `2026-12-29` | 补充上下文超窗限次重试和输出截断边界脱敏 |
| `v1.2.12` | `2026-12-29` | 补充上层控制的模型调用有限重试和失败元数据策略 |
| `v1.2.13` | `2026-12-29` | 补充单实例锁、执行租约元数据、启动恢复和 Tool 配对修复 |
| `v1.2.14` | `2026-12-29` | 补充任务总截止时间向模型、重试、工具和沙箱的执行链传播 |
| `v1.2.15` | `2026-12-29` | 冻结 `v0.1.0` 功能基线与当前架构边界 |
| `v1.2.16` | `2027-01-01` | 分离共享 AgentRuntime、CLI 前端和兼容入口，预留 TUI/GUI 接入边界 |
| `v1.2.17` | `2027-01-01` | 增加本地 JSON-RPC Gateway，明确 CLI 直连与 Node/Tauri/Electron 间接接入 |
| `v1.2.18` | `2027-01-01` | 删除旧 `main.py` 兼容入口，CLI 只保留 `entrypoints/cli.py` 单一权威路径 |

## 1. 范围与架构目标

当前阶段的 Multi-Model 指：

- 通过配置接入多个模型供应商；
- 通过统一接口屏蔽供应商协议差异；
- 一次模型请求选择一个模型；
- 根据模型能力判断是否支持 Tool Calling、推理模式和流式输出。

后续能力：

- 自动模型路由和失败降级；
- 同一任务内多模型协作；
- 后台任务调度；
- 多用户 RBAC/ABAC。

这些能力只有在需求明确后再增加，不提前进入第一版架构。

架构目标：

- Agent Core 只依赖抽象接口，不依赖供应商 SDK；
- 模型、工具、安全、沙箱、上下文和存储各有单一职责；
- 所有副作用经过参数校验、授权、审计和受控执行；
- 数据库与外部执行通过状态机处理不确定性；
- 高风险操作默认拒绝、失败关闭；
- 模块通过 Protocol、纯数据对象和 `bootstrap.py` 协作；
- 详细设计可以演进，但不能突破本基线。

## 2. 模块与详细设计映射

| 模块 | 核心职责 | 详细设计 |
| --- | --- | --- |
| `runtime` / `entrypoints` / `gateway` | 共享运行时、Python CLI 入口、本地 JSON-RPC Gateway | [runtime-and-gateway.md](doc/design/runtime-and-gateway.md) |
| `bootstrap` | 组合根、生命周期和资源装配 | [configuration-and-resources.md](doc/design/configuration-and-resources.md) |
| `core` | Agent 调度、模型/工具循环和消息管理 | 本文档 |
| `domain` | 跨模块共享的请求、响应、消息、执行和配置类型 | 由相关专题共同定义 |
| `adapters` / `factory` | 供应商协议、终止原因、推理字段、模型创建 | [model-protocol-adaptation.md](doc/design/model-protocol-adaptation.md) |
| `context` | 上下文选择、Token 预算、压缩和摘要 | [context-management.md](doc/design/context-management.md) |
| `skills` | Skill 发现、选择、manifest、快照和受控调用 | [skills.md](doc/design/skills.md) |
| `tools` / Tool Executor | ToolSpec、参数校验、执行协调、超时和结果回填 | [tools-and-execution.md](doc/design/tools-and-execution.md) |
| `security` | 授权上限、审批、资源保护、输出保护和审计 | [security-and-sandbox.md](doc/design/security-and-sandbox.md) |
| `sandbox` | 任务级隔离执行、工作区、镜像、后端和资源限制 | [security-and-sandbox.md](doc/design/security-and-sandbox.md) |
| `storage` / 可靠性 | 持久化、事务、执行状态机、崩溃恢复和迁移 | [storage-and-reliability.md](doc/design/storage-and-reliability.md) |
| `config` / `resources` | 配置加载、运行目录和包内静态资源 | [configuration-and-resources.md](doc/design/configuration-and-resources.md) |
| `utils` | 日志、异常和少量纯辅助函数 | 本文档 |

## 3. 目标目录结构

```text
personal-agent/
│
├── ARCHITECT.md
├── pyproject.toml
├── uv.lock
├── README.md
├── .env                         # 本地密钥，不提交
├── .env.example
├── .gitignore
│
├── config/
│   ├── models.yaml
│   ├── settings.yaml
│   ├── security.yaml
│   ├── sandbox.yaml
│   └── skills.yaml
│
├── skills/                      # 随项目维护的内置 Skills
│   ├── code_review/
│   │   ├── SKILL.md
│   │   ├── references/
│   │   ├── scripts/
│   │   └── assets/
│   ├── excel_analysis/
│   │   ├── SKILL.md
│   │   ├── references/
│   │   ├── scripts/
│   │   └── assets/
│   └── report_generation/
│       ├── SKILL.md
│       ├── references/
│       ├── scripts/
│       └── assets/
│
├── data/                        # 运行时数据，默认不提交
│   ├── agent.db
│   ├── uploads/
│   ├── outputs/
│   ├── sandboxes/
│   ├── skill_snapshots/         # Skill manifest 校验后的只读快照
│   ├── transactions/            # isolated_copy 文件应用事务 journal 和备份
│   └── skills/                  # 用户安装或修改的本地 Skills
│
├── logs/                        # 运行时日志，不提交
│   └── agent.log
│
├── doc/
│   └── design/
│       ├── README.md
│       ├── configuration-and-resources.md
│       ├── model-protocol-adaptation.md
│       ├── context-management.md
│       ├── skills.md
│       ├── tools-and-execution.md
│       ├── security-and-sandbox.md
│       └── storage-and-reliability.md
│
├── ui-tui/                      # 后续：Node.js/TypeScript TUI
│
├── ui-gui/                      # 后续：Tauri 或 Electron 桌面 GUI
│
├── src/
│   └── agent/
│       ├── __init__.py
│       ├── runtime.py          # 与前端无关的共享运行时
│       ├── bootstrap.py
│       │
│       ├── entrypoints/
│       │   ├── __init__.py
│       │   └── cli.py           # Python CLI，直接调用 AgentRuntime
│       │
│       ├── gateway/
│       │   ├── __init__.py
│       │   ├── protocol.py      # JSON-RPC 2.0 消息与序列化
│       │   ├── server.py        # 方法分发和运行时桥接
│       │   ├── approvals.py     # 前端审批事件桥接
│       │   └── stdio.py         # sidecar stdio 入口
│       │
│       ├── core/
│       │   ├── __init__.py
│       │   ├── agent.py
│       │   ├── agent_loop.py
│       │   ├── model_retry.py
│       │   └── message_manager.py
│       │
│       ├── domain/
│       │   ├── __init__.py
│       │   ├── common.py
│       │   ├── model_config.py
│       │   ├── execution.py
│       │   ├── request.py
│       │   └── response.py
│       │
│       ├── adapters/
│       │   ├── __init__.py
│       │   ├── base.py
│       │   └── openai_compatible.py
│       │
│       ├── factory/
│       │   ├── __init__.py
│       │   └── model_factory.py
│       │
│       ├── context/
│       │   ├── __init__.py
│       │   ├── context_manager.py
│       │   ├── message_selector.py
│       │   ├── token_counter.py
│       │   ├── compressor.py
│       │   └── summarizer.py
│       │
│       ├── skills/
│       │   ├── __init__.py
│       │   ├── schemas.py
│       │   ├── skill_manager.py
│       │   ├── skill_registry.py
│       │   ├── skill_loader.py
│       │   └── skill_selector.py
│       │
│       ├── tools/
│       │   ├── __init__.py
│       │   ├── spec.py
│       │   ├── registry.py
│       │   ├── executor.py
│       │   └── builtin/
│       │       ├── __init__.py
│       │       ├── file_tools.py
│       │       ├── command_tools.py
│       │       ├── build_tools.py
│       │       ├── skill_tools.py
│       │       ├── sandbox_diff_tools.py
│       │       └── search_tools.py
│       │
│       ├── security/
│       │   ├── __init__.py
│       │   ├── manager.py
│       │   ├── types.py
│       │   ├── policy.py
│       │   ├── approval.py
│       │   ├── resource_guard.py
│       │   ├── output_guard.py
│       │   └── audit.py
│       │
│       ├── sandbox/
│       │   ├── __init__.py
│       │   ├── types.py
│       │   ├── policy.py
│       │   ├── runner.py
│       │   ├── manager.py
│       │   ├── workspace.py
│       │   ├── image_resolver.py
│       │   ├── image_manager.py
│       │   ├── output_collector.py
│       │   ├── transactions.py
│       │   └── backends/
│       │       ├── __init__.py
│       │       ├── base.py
│       │       └── docker.py
│       │
│       ├── storage/
│       │   ├── __init__.py
│       │   ├── database.py
│       │   ├── interfaces.py
│       │   ├── instance_lock.py
│       │   ├── memory.py
│       │   ├── recovery.py
│       │   ├── migrations/
│       │   ├── orm/
│       │   │   ├── __init__.py
│       │   │   ├── conversation.py
│       │   │   ├── message.py
│       │   │   ├── tool_execution.py
│       │   │   ├── skill_invocation.py
│       │   │   ├── approval_request.py
│       │   │   └── audit_log.py
│       │   └── repositories/
│       │       ├── __init__.py
│       │       ├── conversation_repository.py
│       │       ├── message_repository.py
│       │       ├── execution_repository.py
│       │       ├── skill_repository.py
│       │       ├── approval_repository.py
│       │       └── audit_repository.py
│       │
│       ├── config/
│       │   ├── __init__.py
│       │   └── config_loader.py
│       │
│       ├── resources/
│       │   ├── __init__.py
│       │   └── tokenizers/
│       │       └── <tokenizer_id>/
│       │           ├── tokenizer.json
│       │           ├── tokenizer_config.json
│       │           └── LICENSE       # 如上游分发要求
│       │
│       └── utils/
│           ├── __init__.py
│           ├── logger.py
│           ├── exceptions.py
│           └── helpers.py
│
└── tests/
    ├── __init__.py
    ├── test_adapters.py
    ├── test_agent.py
    ├── test_approval.py
    ├── test_config.py
    ├── test_context.py
    ├── test_docker_integration.py
    ├── test_instance_lock.py
    ├── test_gateway.py
    ├── test_cli.py
    ├── test_runtime.py
    ├── test_model_factory.py
    ├── test_model_retry.py
    ├── test_openai_sdk_streaming.py
    ├── test_recovery_integration.py
    ├── test_sandbox.py
    ├── test_security.py
    ├── test_skills.py
    ├── test_storage.py
    ├── test_task_budget.py
    ├── test_token_counter.py
    └── test_tools.py
```

## 4. 模块依赖方向

### 4.1 主要依赖

```text
entrypoints/cli.py（Python CLI）
  └── runtime.py
        └── bootstrap.py（组合根）
              ├── config_loader
              ├── model_factory -> adapters
              ├── repositories -> storage
              ├── tool_registry -> tools
              ├── security_manager
              ├── sandbox_runner
              ├── context_manager
              └── Agent -> core modules

ui-tui/（Node.js，后续）
  └── stdio JSON-RPC -> gateway/stdio.py
                            └── runtime.py

ui-gui/（Tauri/Electron，后续）
  └── sidecar stdio JSON-RPC -> gateway/stdio.py
                                     └── runtime.py

Agent Loop
  ├── ModelAdapter
  ├── ToolExecutor
  │     ├── ToolRegistry
  │     ├── SecurityManager
  │     ├── Local Tool + ResourceGuard
  │     ├── SandboxRunner
  │     ├── OutputGuard
  │     └── AuditSink
  ├── ContextManager
  ├── MessageManager
  └── Repository interfaces

Adapters
  └── domain

Context
  └── domain + TokenCounter + Compressor

Skills
  └── SkillRegistry / SkillLoader；脚本执行经 ToolExecutor

SecurityManager
  ├── Policy / Approval
  ├── Repository interfaces
  └── domain

SandboxRunner
  ├── SandboxPolicy / Workspace / Image / OutputCollector
  ├── SandboxBackend
  └── domain
```

### 4.2 禁止的依赖

- Adapter 不依赖 Core、Storage、Skill、Security 或 Sandbox。
- Agent Core 不出现供应商名称或协议分支。
- Security 不依赖 Tool Registry、Tool Executor、Sandbox 和 Core。
- Sandbox 不依赖 Security Manager；它只接受可信层传入的领域约束。
- Sandbox Backend 不解析业务授权，也不读取模型原始参数。
- SkillLoader 不执行脚本，也不启动 Shell/Python。
- Context Manager 不修改数据库历史。
- Repository 不依赖 Core，只处理领域对象和持久化映射。
- 业务模块不自行读取 YAML、创建全局单例或绕过 `bootstrap.py`。
- CLI/TUI/GUI 不直接创建 `AgentLoop` 或调用 `ToolExecutor`，统一经 `AgentRuntime.run_turn`。
- `runtime.py` 不导入 CLI、Gateway 传输或任何界面/进程退出相关模块。
- `gateway/` 不实现第二套 AgentLoop、工具调度或安全决策，只做协议转换和事件桥接。
- 外部 Node/Tauri/Electron 前端不直接读取 SQLite 或导入 Python 内部模块。

## 5. 关键架构边界

### 5.1 前端、共享运行时与 Agent Core

- Python CLI 直接调用 `AgentRuntime`；它只负责终端输入输出、参数解析和终端审批。
- Node.js TUI、Tauri/Electron GUI 属于跨语言外部客户端，只通过本地 `gateway/` 间接访问 `AgentRuntime`。
- Gateway 默认是本机 stdio sidecar，不是必须部署的 Web 后端，也不默认监听网络端口。
- Gateway 通过 JSON-RPC 2.0 处理方法请求、流式事件、取消和审批回复；不复制 Agent Core、Tool Executor 或 Security 逻辑。
- `AgentRuntime` 统一负责应用生命周期、会话 ID、模型选择、流式回调和取消令牌。
- TUI/GUI 后续通过 Gateway 注入自己的 `ApprovalManager` 或审批桥接，不修改 Agent Core。
- Python CLI 的唯一入口为 `entrypoints/cli.py`，不再保留 `main.py` 兼容层。
- 详细规则见 [runtime-and-gateway.md](doc/design/runtime-and-gateway.md)。

### 5.2 Agent Core 与模型协议

- Adapter 归一化终止原因、调用错误和输出完整性，保留原始供应商值。
- 本地用户取消、服务端中断、输出截断、上下文超窗、安全拦截和资源不足必须区分。
- 推理内容是领域字段；是否展示、持久化和回传由模型 Profile 决定。
- 只有完整成功的 Tool Call 才能进入 Tool Executor。
- 详细规则见 [model-protocol-adaptation.md](doc/design/model-protocol-adaptation.md)。

### 5.3 Security、Tool Executor 与 Sandbox

- Security 生成默认拒绝的 `AuthorizationCeiling`，不执行工具。
- ToolSpec 声明 `CapabilityDemand`。
- SandboxPolicy 只能在授权上限内编译最终 `ExecutionConstraints`；需求越界或冲突直接拒绝。
- Tool Executor 负责调度、约束落实、执行前审计和结果回填。
- 沙箱可以复用，但授权、审批和访问范围不能复用。
- 本地文件工具由 Resource Guard 逐次检查；容器命令的真实边界是工作区模式、挂载和沙箱隔离。
- 详细规则见 [security-and-sandbox.md](doc/design/security-and-sandbox.md) 和 [tools-and-execution.md](doc/design/tools-and-execution.md)。

### 5.4 消息、上下文与存储

- Storage 保存完整历史和外部副作用记录。
- MessageManager 管理当前内存会话和顺序。
- Context Manager 只生成当前请求视图，不修改历史。
- Context 只做 Token 预算和历史选择，不替代执行期字节限制或安全脱敏。
- 详细规则见 [context-management.md](doc/design/context-management.md) 和 [storage-and-reliability.md](doc/design/storage-and-reliability.md)。

### 5.5 数据库与外部副作用

- 数据库事务不能原子回滚 Docker、文件写入或外部命令。
- 每次执行使用持久化状态机、稳定 `execution_id`、后端关联标签和租约恢复。
- 无法确认副作用的 `UNKNOWN` 默认不自动重试。
- 审批与 Execution 一对一；消费、预留和执行前审计保持一致。
- 详细规则见 [storage-and-reliability.md](doc/design/storage-and-reliability.md)。

### 5.6 Skill 与 Tool

- Skill 提供方法、流程和资源；
- Tool 提供可执行操作；
- Skill 脚本必须从校验后的不可变快照通过受控 Tool 执行；
- 详细规则见 [skills.md](doc/design/skills.md)。

### 5.7 配置与包内资源

- `domain/model_config.py` 定义配置值对象；`config_loader.py` 读取和校验配置。
- 运行数据、配置数据和包内资源必须分离。
- Tokenizer 等静态资源属于通用包资源，不按供应商建立架构专章。
- 详细规则见 [configuration-and-resources.md](doc/design/configuration-and-resources.md)。

## 6. 架构红线

1. 模型供应商差异只能由 Adapter 隔离并归一化；Core 不依赖供应商 SDK 或协议分支。
2. 模型只能提出完整 Tool Call，不能控制后端、镜像、挂载、网络、凭据或安全策略；不完整调用一律不执行。
3. Security 只负责授权上限、审批和安全约束；SandboxPolicy 只能在上限内编译，越界必须拒绝。
4. 外部程序统一经 Tool Executor 和 Sandbox Runner；Skill 脚本也不能绕过。
5. 每次 Tool Call 重新授权；沙箱和审批都不复用授权。
6. 外部副作用不能与数据库原子提交，必须使用持久化状态机、稳定关联和租约；`UNKNOWN` 不自动重试。
7. 高风险操作先通过执行前审计屏障；审批与 Execution 一对一。
8. Skill 内容绑定 manifest 并从不可变快照执行；Secret 不进入沙箱，环境变量只使用显式白名单。
9. 原始输出、持久化日志和模型输出严格分层；Output Collector、Output Guard、Context Manager 不互相替代。
10. 超时按任务剩余截止时间传递；无法确定安全结果时失败关闭。
11. Python CLI 直连共享 `AgentRuntime`；Node/TUI/GUI 只能经本地 Gateway 调用同一运行时，任何前端都不得复制循环、绕过安全层或直接调用执行器。
12. Gateway 默认只提供本地 stdio 传输；若未来增加 Socket/WebSocket/HTTP，必须作为显式传输层并配套认证与网络边界，不能改变 AgentRuntime 的安全语义。

## 7. 测试策略

| 测试范围 | 目标 |
| --- | --- |
| 单元测试 | Domain、配置、Token 估算、策略、状态转换和纯函数 |
| 适配器测试 | 请求/响应转换、终止原因、错误、流式、推理历史和 Tool Call 合并 |
| 工具与安全测试 | 参数校验、授权、审批、审计、路径边界、沙箱约束和拒绝路径 |
| 状态与恢复测试 | 事务、状态机、租约、标签恢复、`UNKNOWN` 和幂等 |
| 集成测试 | 模型模拟、临时数据库、模拟后端和端到端 Agent Loop |
| 契约测试 | 后续多 Adapter/Backend 出现后增加到 `tests/contract/` |

测试不依赖真实 API 或真实用户数据。安全测试覆盖拒绝和绕过路径，不只是成功路径。

## 8. 开发顺序与阶段门禁

### 8.1 阶段门禁

| 阶段 | 涉及模块 | 允许的桩/简化 | 必须 Fail-Closed |
| --- | --- | --- | --- |
| 1–2 | Domain、配置、Adapter、Factory、TokenCounter | 内存配置、模拟模型响应 | 密钥仅 env 引用；能力不支持直接报错；无工具执行 |
| 3–4 | Tools、Security、Core | Protocol + In-Memory/Null Repository 仅用于测试 | 只开放只读工具；路径/TOCTOU 拒绝；高风险工具禁用 |
| 5 | Storage、Context | 单机 SQLite WAL、本地租约 | 消息/Tool 配对；状态只向前；`UNKNOWN` 不重试；必要审计失败拒绝 |
| 6–7 | Sandbox、镜像解析与构建 | 预配置固定 digest 镜像 | 默认断网、非 root、无宿主回退、凭据隔离、未授权写宿主禁止 |
| 8–9 | Skills、完整审批、高风险工具、集成测试 | 仅测试环境假后端 | Skill 快照、审批一对一、执行前审计、删除/高风险命令需授权 |

### 8.2 实现顺序

1. 领域模型与配置；
2. 模型 Adapter、Factory 和 Token Counter；
3. Tool 契约、Security 授权上限、编译契约和本地只读工具；
4. Agent Core 最小循环；
5. Storage、执行状态机和 Context；
6. Docker 沙箱最小实现与受限 `run_command`；
7. 镜像解析和受控构建；
8. Skills、完整审批和高风险工具；
9. 整体集成、恢复和安全验证。

阶段 3 的 Repository 桩只用于契约和测试，不能支持真实高风险执行。阶段 6 才启用受限 `run_command`，阶段 8 再逐步扩大风险范围。

## 9. 初期实现范围

第一版先从以下基础结构开始：

```text
src/agent/
├── __init__.py
├── bootstrap.py
├── domain/
│   ├── __init__.py
│   ├── model_config.py
│   ├── execution.py
│   ├── request.py
│   ├── response.py
│   └── common.py
├── adapters/
│   ├── __init__.py
│   ├── base.py
│   └── openai_compatible.py
├── factory/
│   ├── __init__.py
│   └── model_factory.py
├── config/
│   ├── __init__.py
│   └── config_loader.py
├── context/
│   ├── __init__.py
│   └── token_counter.py
└── resources/
    ├── __init__.py
    └── tokenizers/
        └── <tokenizer_id>/
            ├── tokenizer.json
            ├── tokenizer_config.json
            └── LICENSE       # 如上游分发要求
```

等基础模块有明确实现和测试，再逐步增加 Tool、Security、Core、Storage、Context、Sandbox、Skills 和高风险能力。

## 10. 文档演进规则

- 架构边界变化先更新本文件，再同步相关详细设计。
- 详细设计在 `doc/design/` 内按模块维护，不回流到本文件。
- 重要且不易逆的技术选择使用 ADR 记录。
- 供应商差异放入 Provider Profile 或 Adapter 设计，不在架构基线中增加供应商专章。
- 每次修改文档时更新版本号、日期和变更记录。
