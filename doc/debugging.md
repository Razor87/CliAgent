# 调试验证指南

本文档说明如何查看结构化日志、定位链路和单步调试代码。

## 1. 开启 DEBUG 日志

命令行：

```bash
uv run razor-agent --debug --chat
```

环境变量：

```bash
AGENT_LOG_LEVEL=DEBUG uv run razor-agent --chat
```

优先级：

```text
--debug > AGENT_LOG_LEVEL > config/settings.yaml 中的 log_level
```

日志是写入标准错误流的单行 JSON：

```bash
uv run razor-agent --debug --chat 2>debug.jsonl
tail -f debug.jsonl | jq .
```

## 2. 关联字段

| 字段 | 说明 |
| --- | --- |
| `trace_id` | Agent 任务运行范围 |
| `span_id` | 单次工具执行范围 |
| `conversation_id` | SQLite 会话 ID |
| `task_id` | 当前任务 ID |
| `execution_id` | Tool Execution ID |
| `sandbox_id` | Docker 容器 ID |
| `model_id` | 模型配置 ID |

常用过滤：

```bash
jq -c 'select(.event == "上下文已准备" or .event == "已收到模型响应")' debug.jsonl
jq -c 'select(.trace_id == "<trace-id>")' debug.jsonl
jq -c 'select(.event | startswith("沙箱"))' debug.jsonl
```

## 3. 主要 DEBUG 事件

| 链路 | 事件示例 |
| --- | --- |
| 启动 | `配置已加载`、`数据库已就绪`、`工具已注册` |
| CLI | `命令行已启动`、`收到会话输入`、`会话轮次完成` |
| Agent Loop | `Agent迭代开始`、`模型请求开始`、`已收到模型响应` |
| Context | `上下文已准备`、`Tokenizer后端已选择`、`Token用量已记录` |
| Adapter | `供应商请求已准备`、`供应商流式响应已归一化`、`供应商错误已映射` |
| Tool | `工具执行已创建`、`工具资源已解析`、`工具授权已决定` |
| Resource | `资源路径已规范化`、`资源访问已检查`、`开始写入资源` |
| Sandbox | `已请求沙箱执行`、`沙箱命令开始`、`沙箱会话已创建` |
| Compose | `Compose解析开始`、`Compose解析完成`、`Compose启动顺序已确定` |
| 审批 | `已请求审批`、`已收到审批结果` |
| 事务 | `文件事务准备开始`、`文件事务提交完成`、`文件事务恢复开始` |
| 存储 | `执行记录已创建`、`执行状态已转换`、`审批已消费` |
| 恢复 | `启动恢复已检查`、`执行已标记为未知` |

日志不会记录 Prompt 正文、文件内容、Tool 参数值、模型输出正文或 API Key。凭据语义字段名会二次脱敏。

更完整的字段和格式化设计见 [observability.md](design/observability.md)。

## 4. 使用 pdb

单步调试：

```bash
uv run python -m pdb -m agent.entrypoints.cli --chat
```

推荐排查顺序：

1. 用 `--debug` 查看事件和 ID；
2. 按 `conversation_id`、`task_id`、`execution_id` 或 `trace_id` 过滤；
3. 定位到 CLI、Agent Loop、Context、Adapter、Tool Executor 或 Sandbox；
4. 再用 pdb 或断点检查对象状态。

