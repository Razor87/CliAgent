# Razor Agent

一个带安全边界、工具执行、持久化和沙箱的 Multi-Model Agent。

> 当前版本：`v0.1.0`，状态：**功能冻结**。  
> 冻结日期：`2026-12-29`。  
> 本轮冻结后只处理缺陷、安全问题和验证问题；新功能进入后续迭代计划。

## 功能概览

- OpenAI 兼容模型接入、流式响应、推理历史、终止原因和有限重试；
- Agent Loop、上下文预算、历史裁剪和确定性摘要；
- 受控本地文件工具、Skills、审批、审计和执行状态机；
- SQLite 多轮会话、崩溃恢复和单实例保护；
- Docker Sandbox、隔离副本、镜像构建和受控网络；
- Compose 受限计划、依赖启动、健康检查和有界重启；
- 受控代理容器生命周期及内置 HTTPS CONNECT 代理；
- CLI 单次请求、多轮 REPL 和结构化调试日志。
- 共享 AgentRuntime、Python CLI 和本地 stdio JSON-RPC Gateway，预留 Node TUI / Tauri/Electron GUI 接入。

## 环境准备

```bash
cp .env.example .env
uv sync
```

在 `.env` 中配置：

```dotenv
DEEPSEEK_API_KEY=your-api-key
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-flash
```

## 快速开始

单次请求：

```bash
uv run razor-agent "你好，请介绍一下你自己。"
```

多轮交互：

```bash
uv run razor-agent --chat
```

主命令为 `razor-agent`；旧命令 `agent` 继续保留为兼容别名。
运行时进程标题和当前线程名为 `razor-agent`，在 `ps`、`top`、`htop` 中不会只显示为 `python`。

`--chat` 进入项目自己实现的命令行 REPL，不是 IPython，也不是 Python 解释器。它使用标准 `input()`，当前没有 IPython 魔法命令、对象检查或补全。

```text
Conversation: <conversation-id>
输入 /exit 或 /quit 结束。
You> 第一轮问题
Agent> 第一轮回答

You> 第二轮问题
Agent> 第二轮回答
```

同一 REPL 中每一轮都会创建新的 task，但共享同一个 `conversation_id` 和 SQLite 历史。用户、Assistant、Tool Call 和 Tool Result 会按顺序持久化。

退出命令：

```text
/exit
/quit
exit
quit
```

继续已有会话：

```bash
uv run razor-agent --chat --conversation-id <conversation-id>
uv run razor-agent --conversation-id <conversation-id> "继续分析这个问题"
```

其他常用参数：

```bash
uv run razor-agent --model deepseek_flash "你好"
uv run razor-agent --show-reasoning "分析这个问题"
uv run razor-agent --no-stream "你好"
uv run razor-agent --skill code_review "审查当前项目"
```

内置 Skill 位于 `skills/`，用户 Skill 位于 `<AGENT_DATA_DIR>/skills/`。

## 本地 Gateway

Node.js TUI 和 Tauri/Electron GUI 通过本地 JSON-RPC sidecar 接入共享运行时：

```bash
uv run razor-agent-gateway --stdio
```

Gateway 默认通过 stdin/stdout 通信，不监听网络端口；协议和事件见 [运行时与 Gateway 设计](doc/design/runtime-and-gateway.md)。

## 安全默认值

以下能力默认关闭：

- 本地文件写入和删除；
- Docker 命令执行；
- 项目镜像构建；
- `workspace_write`；
- 受控联网；
- Compose 服务启动；
- 用户 Skill 脚本。

启用方式、配置示例和高级操作见 [运行与配置操作指南](doc/operations.md)。

## 调试

开启详细 JSON 调试日志：

```bash
uv run razor-agent --debug --chat
AGENT_LOG_LEVEL=DEBUG uv run razor-agent --chat
```

日志写入标准错误流：

```bash
uv run razor-agent --debug --chat 2>debug.jsonl
tail -f debug.jsonl | jq .
```

日志的 `event` 文本使用中文；`timestamp`、`level`、`logger`、`trace_id`、`execution_id` 等结构化字段名和状态枚举保持英文，便于稳定过滤和程序处理。日志不会记录 Prompt 正文、文件内容、Tool 参数值、模型输出正文或 API Key。日志字段、`jq` 过滤和 `pdb` 用法见 [调试指南](doc/debugging.md)。

## 测试

启动单元测试（不启动 Docker，也不访问真实模型供应商）：

```bash
uv run pytest -q -m 'not docker and not live and not sse'
```

运行全量默认测试：

```bash
uv run pytest
```

推送到 GitHub 后，`.github/workflows/unit-test.yml` 会在 `master` 的 Push/PR 时自动运行上述单元测试，也可在 Actions 页面手动触发。

测试说明、真实 Docker 测试和真实供应商 smoke test 见 [测试指南](doc/testing.md)。

## 许可证

本项目采用 [MIT + No Capture License (MITNC-1.1)](LICENSE)。该许可证在 MIT 风格授权的基础上，按行为排除同时利用公开作品训练通用模型、又限制公众研究或进行排他性 VIP 开放的特定主体，并提供停止相关行为后的恢复机制。

MITNC-1.1 属于源代码可用（source-available）许可证，不是 OSI 定义的开源许可证；GitHub 会将其识别为 `Other`。

## 文档

- [运行与配置操作指南](doc/operations.md)
- [调试指南](doc/debugging.md)
- [测试指南](doc/testing.md)
- [系统架构基线](ARCHITECT.md)
- [详细设计文档索引](doc/design/README.md)
- [版本变更记录](CHANGELOG.md)

