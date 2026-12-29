# 结构化日志与可观测性设计

> 状态：详细设计 `v1.0.3`  
> 日期：`2026-12-29`  
> 上级基线：[ARCHITECT.md](../../ARCHITECT.md)  
> 适用模块：`utils/logger.py`、`bootstrap.py`、`core/`、`tools/executor.py` 和 `sandbox/manager.py`

## 1. 目标与边界

日志用于关联请求、模型调用、工具执行和沙箱生命周期，不承担审计事实的唯一来源。

- 审计事件由 `AuditSink` 持久化，日志用于运行排障；
- 日志只记录固定事件名、状态和关联 ID；
- 日志不记录 API Key、密码、私钥、完整模型输入、文件内容或原始工具输出；
- `trace_id`、`span_id` 用于当前进程内关联，后续可映射到 OpenTelemetry；
- 不因为添加日志而扩大任务参数或工具参数的传播范围。

## 2. 输出格式

日志以单行 JSON 写入标准错误流，并遵循配置的 `settings.log_level`：

```json
{
  "timestamp": "2026-12-29T12:00:00+00:00",
  "level": "INFO",
  "logger": "agent.tool_executor",
  "event": "执行成功",
  "execution_id": "...",
  "trace_id": "...",
  "span_id": "...",
  "conversation_id": "...",
  "task_id": "..."
}
```

代码内部仍使用稳定的英文事件标识，由 `JsonLogFormatter` 集中映射为中文 `event` 文本；JSON 字段名、日志级别、模块名、关联 ID 和状态枚举保持英文，确保 `jq` 和自动处理稳定。

可接受级别限定为 Python 标准日志级别。未知级别在配置加载时失败关闭。

启用 DEBUG：

- 命令行 `--debug` 覆盖为 `DEBUG`；
- 环境变量 `AGENT_LOG_LEVEL=DEBUG` 覆盖配置文件；
- 优先级：`--debug` > `AGENT_LOG_LEVEL` > `config/settings.yaml`。

## 3. 关联字段

| 字段 | 含义 |
| --- | --- |
| `trace_id` | 一次 Agent 任务或会话运行范围的关联 ID |
| `span_id` | 单次工具执行或操作范围的关联 ID |
| `conversation_id` | 持久化会话 ID |
| `task_id` | 当前任务 ID |
| `execution_id` | Tool Execution ID |
| `sandbox_id` | Docker 容器 ID |
| `model_id` | 配置中的模型标识，不包含凭据 |

各模块通过 `StructuredLogger.bind_context()` 传递这些字段，不能通过格式化原始异常或参数拼接敏感信息。

## 4. 事件约定

- `event` 文本使用稳定中文短语；
- 生命周期事件表达发生了什么，例如 `执行已开始`、`沙箱命令完成`；
- 状态枚举保持英文，例如 `succeeded`、`failed`、`unknown`；
- 重试事件记录错误分类、尝试次数和延迟，不记录供应商原始错误正文；
- 失败事件优先记录 `error_type` 或固定错误码，不记录未经脱敏的 `str(exc)`。

## 5. 敏感字段与长度保护

Logger 在序列化前执行第二层保护：

- `api_key`、`authorization`、`credential`、`password`、`private_key`、`secret` 等字段值整体替换为 `[REDACTED]`；
- `token`、`access_token`、`refresh_token`、`id_token` 等凭据字段同样替换；
- `token_count`、`max_tokens` 等非秘密计数不误判；
- 超长字符串在日志字段层截断，避免单个字段无限膨胀；
- 异常堆栈默认不写入；确需写入时仍须先完成脱敏和访问控制。

Logger 字段保护不能替代调用方责任。业务代码不应把完整请求参数、工具输出或文件内容作为日志字段。

## 6. 当前模块映射

| 模块 | 记录内容 |
| --- | --- |
| `bootstrap.py` | 应用启动、启动恢复摘要、实例就绪 |
| `core/agent_loop.py` | Agent 启动、模型重试分类和延迟 |
| `tools/executor.py` | 审计事件对应的结构化运行日志 |
| `sandbox/manager.py` | 沙箱会话创建和命令执行结果摘要 |

DEBUG 事件覆盖：

- `配置已加载`、`数据库已就绪`、`工具已注册`；
- `Agent迭代开始`、`上下文已准备`、`模型请求开始`；
- `模型调用失败`、`模型调用重试`、`已收到模型响应`；
- `供应商请求已准备`、`供应商响应已归一化`、`供应商流式响应已归一化`；
- `工具执行已创建`、`工具资源已解析`、`工具授权已决定`、`工具处理器开始`；
- `资源路径已规范化`、`资源访问已检查`、`资源内容哈希已计算`；
- `上下文裁剪开始`、`上下文原子单元已分组`、`上下文摘要已选择`、`上下文裁剪完成`；
- `已请求沙箱执行`、`沙箱执行计划已确定`、`沙箱命令开始`、`沙箱会话已创建`；
- `Compose解析开始`、`Compose解析完成`、`Compose启动顺序已确定`；
- `已请求审批`、`已收到审批结果`；
- `文件事务准备开始`、`文件事务提交完成`、`文件事务回滚开始`、`文件事务恢复完成`；
- `执行记录已创建`、`执行状态已转换`、`审批已消费`；
- `启动恢复已检查`、`执行已标记为未知`、`工具结果已补全`。

事件字段只包含状态、计数、ID、持续时间、类型和键名，不包含 Prompt 正文、Tool 参数值、文件内容或模型输出正文。

日志导出到外部后端、OpenTelemetry Span 和指标系统不属于第一版职责。

## 7. 测试要求

- JSON 可解析且不包含原始敏感值；
- 上下文字段在绑定后稳定传递；
- `token_count`、`max_tokens` 不被误脱敏；
- 不同配置调用不会重复安装同类型 Handler；
- Tool Execution 日志携带一致的 `execution_id`、`trace_id` 和 `span_id`；
- 非法 `log_level` 在配置加载阶段失败。
