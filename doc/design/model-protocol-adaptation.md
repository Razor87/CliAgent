# 多模型协议适配与终止结果统一规范

> 状态：详细设计 `v1.0.2`  
> 日期：`2026-12-29`  
> 上级基线：[ARCHITECT.md](../../ARCHITECT.md)  
> 适用范围：`domain/response.py`、`adapters/`、`context/`、`core/agent_loop.py` 和模型配置

本文档定义多模型接入时的终止原因归一化、错误分类、思考内容留存、流式合并、上下文策略和 Token 预算规则。它不新增顶层模块，只补充现有 Adapter、Domain、Context 和 Agent Loop 的跨模块契约。

## 1. 目标与非目标

目标：

- 让 Core 和 Context 只处理统一领域结果，不出现 `if provider == ...` 分支。
- 保留供应商原始状态，支持排障和策略审计。
- 区分正常结束、输出截断、上下文超窗、安全拦截、资源不足、用户取消和服务端中断。
- 保证不完整的 Tool Call 永远不会被执行。
- 让推理内容按模型策略正确展示、持久化和回传。
- 按模型独立估算 Token，并用真实 usage 校准。

非目标：

- 不在第一版实现自动模型路由或失败降级。
- 不把所有供应商参数强行统一为同一套采样参数。
- 不保证仅靠正则识别所有未知秘密。
- 不自动调用收费 API 做模型能力探测。

## 2. 供应商差异核对

以下是当前官方接口中与本设计直接相关的差异。供应商协议会变化，所有映射必须属于带版本的 Provider Profile，不能硬编码为永久事实。

| 供应商 | 终止原因 | 思考内容 | 流式与工具 |
| --- | --- | --- | --- |
| DeepSeek | 官方列出 `stop`、`length`、`content_filter`、`tool_calls`、`insufficient_system_resource`、`aborted` | 思考模式返回 `reasoning_content`；请求携带 `tools` 时，后续请求必须回传历史 `reasoning_content`，不携带 `tools` 时通常忽略历史推理内容 | 流式 Tool Call 以增量分片返回，需要按 `index` 合并；usage 可能出现在最后一个内容块或终结块 |
| GLM（智谱） | 官方文档中出现 `sensitive`、`network_error`、`model_context_window_exceeded`，以及标准值 | 交错思考与工具调用时必须保留 reasoning content；Preserved Thinking 要求原样回传完整、未修改的历史 reasoning content | 流式异常可能通过 `finish_reason` 表达，而不一定返回普通 HTTP 错误 |
| 千问（Qwen / 百炼） | OpenAI 兼容 Chat 文档列出 `stop`、`length`、`tool_calls`；其他错误可能通过业务错误或模型差异表达 | `enable_thinking`、`clear_thinking` 等参数影响思考模式和历史 reasoning content，具体以模型配置为准 | `tool_stream` 默认关闭，主要影响复杂工具参数是否增量输出；普通字符串参数仍可能在流式调用中分片 |

关键事实：

1. **`aborted` 不等于用户取消**。它只表示生成被中断，必须结合本地取消信号判断。
2. **`length` 可能同时表示输出上限和上下文超窗**，两种情况的恢复动作不同。
3. **历史推理内容不是可选元数据**。DeepSeek 和 GLM 在特定工具/思考模式下要求原样回传，漏传可能导致错误或质量下降。
4. **网络异常不一定有 `finish_reason`**。连接中断、超时或 SSE 未收到终止帧时，应由 Adapter 产生独立的 `ModelCallError`。
5. **内容安全拦截可能既是 `finish_reason`，也可能是业务错误码**。Adapter 必须同时归一化完成状态和异常状态。

## 3. 领域模型

### 3.1 归一化终止原因

`domain/response.py` 定义：

```python
class FinishReason(str, Enum):
    STOP = "stop"
    TOOL_CALLS = "tool_calls"
    LENGTH = "length"
    CONTEXT_LENGTH_EXCEEDED = "context_length_exceeded"
    CONTENT_FILTER = "content_filter"
    RESOURCE_EXHAUSTED = "resource_exhausted"
    CANCELLED_BY_USER = "cancelled_by_user"
    ABORTED_UPSTREAM = "aborted_upstream"
    UNKNOWN = "unknown"
```

规则：

- 本地取消令牌已经触发时，统一归为 `CANCELLED_BY_USER`，优先级高于供应商原始值。
- 服务端返回 `aborted` 或等价中断，且本地没有取消时，归为 `ABORTED_UPSTREAM`。
- 供应商明确返回上下文窗口超限时，归为 `CONTEXT_LENGTH_EXCEEDED`。
- 只有模型自然停止时才归为 `STOP`；流结束但没有成功终态的，不得归为 `STOP`。
- 未识别的扩展值统一归为 `UNKNOWN`，并原样保存 `raw_finish_reason`。

### 3.2 调用错误

网络、协议、鉴权、限流和服务端错误不是模型正常返回的 `finish_reason`，使用独立错误类型：

```python
class ModelCallErrorCategory(str, Enum):
    TRANSPORT = "transport"
    PROTOCOL = "protocol"
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    SERVER = "server"
    INVALID_STREAM = "invalid_stream"
```

`ModelCallError` 至少包含：

- `category`
- `retryable`
- `retry_after`
- `raw_error_code`
- `message`
- `provider_metadata`

`retryable` 只表示传输层是否可以尝试恢复，不代表可以自动重新执行工具。

### 3.3 输出完整性

一个布尔值 `truncated` 不能描述 content、reasoning 和 tool calls 的不同状态。使用：

```python
class OutputState(str, Enum):
    ABSENT = "absent"
    COMPLETE = "complete"
    PARTIAL = "partial"
```

`ModelResponse` 至少包含：

```python
class ModelResponse:
    content: str
    reasoning_content: str | None
    tool_calls: list[ToolCall]
    finish_reason: FinishReason
    raw_finish_reason: str | None
    content_state: OutputState
    reasoning_state: OutputState
    tool_calls_state: OutputState
    usage: UsageInfo | None
    provider_metadata: dict
```

可以基于状态提供只读便捷属性 `truncated`，但状态字段才是权威事实。

### 3.4 推理内容

`reasoning_content` 是领域消息的一等字段，不是普通的不透明元数据：

```python
class Message:
    role: Role
    content: str | None
    reasoning_content: str | None
    tool_calls: list[ToolCall]
    tool_call_id: str | None
    provider_metadata: dict
```

`provider_metadata` 只保存 Adapter 需要解释的供应商专有数据；`reasoning_content` 和 Tool Call 等会参与上下文决策的字段必须进入领域模型。

## 4. Provider Profile 与归一化流程

### 4.1 配置结构

供应商差异优先通过带版本的 Profile 配置：

```yaml
provider_profile_version: "2026-12-29"
provider: deepseek
api_surface: chat_completions
model: deepseek-flash

finish_reason_map:
  stop: stop
  tool_calls: tool_calls
  length: length
  content_filter: content_filter
  insufficient_system_resource: resource_exhausted
  aborted: aborted_upstream

reasoning_history:
  mode: required_with_tools
  preserve_unchanged: true

tokenizer:
  id: deepseek_v4
  version: ...
  safety_margin: ...
```

Profile 需要校验：

- `api_surface`、模型和流式模式必须匹配；
- 映射目标必须是合法 `FinishReason`；
- 不允许未知原始值被配置为 `STOP`；
- 不允许未知 Profile 字段静默忽略；
- `reasoning_history` 策略必须与 Adapter 实现兼容。

### 4.2 归一化顺序

Adapter 按以下顺序生成结果：

1. 检查本地取消信号；已取消则生成 `CANCELLED_BY_USER`。
2. 处理 HTTP、连接、解析和服务端错误，生成 `ModelCallError`。
3. 处理本地取消、超时和流关闭；无法确认是否完整结束时生成 `INVALID_STREAM` 或 `ABORTED_UPSTREAM`。
4. 对终态原始值查询 `finish_reason_map`；未命中则使用 `UNKNOWN`，保留原值。
5. 根据收到内容判断 content、reasoning 和 tool calls 的 `OutputState`。
6. 将供应商扩展字段放入 `provider_metadata`，不得混入核心业务判断。

### 4.3 已知映射示例

| 原始状态/场景 | 归一化结果 |
| --- | --- |
| 正常 `stop` | `STOP` |
| 完整 `tool_calls` | `TOOL_CALLS` |
| 达到输出上限的 `length` | `LENGTH` |
| `model_context_window_exceeded` | `CONTEXT_LENGTH_EXCEEDED` |
| `content_filter` 或 `sensitive` | `CONTENT_FILTER` |
| `insufficient_system_resource` | `RESOURCE_EXHAUSTED` |
| 本地取消 | `CANCELLED_BY_USER` |
| 无本地取消的 `aborted`、`network_error` 中断 | `ABORTED_UPSTREAM` |
| HTTP 超时、连接中断、无终态的 EOF | `ModelCallError` |
| 未映射的新原始值 | `UNKNOWN` |

## 5. 流式状态机

Adapter 必须按流式状态机处理，而不是把每个 chunk 当作独立响应：

```text
OPEN
  -> STREAMING
  -> TERMINATED

OPEN / STREAMING
  -> CANCELLED_BY_USER | INVALID_STREAM | TRANSPORT_ERROR
```

规则：

- 中间块 `finish_reason` 通常为 `null`，不能据此判断已经结束。
- 只有收到供应商明确的成功终态，才能进入 `TERMINATED`。
- 收到 `[DONE]`、EOF 或连接关闭但没有任何有效终态时，不能当作 `STOP`。
- 最终 usage 可能位于独立块，也可能附加在最后一个内容块；两种形式都必须支持。
- Tool Call 按 `index` 合并；`id` 和函数名只取首个有效片段，`arguments` 按顺序拼接。
- 流结束后重新解析每个 Tool Call 的 `arguments`；缺失 ID、名称或非法 JSON 时标记为不完整。
- 对 Qwen 等模型，`tool_stream=false` 只影响复杂参数的增量方式，不能假定所有参数只会出现一次。

## 6. Tool Call 执行门槛

只有同时满足以下条件，Tool Executor 才能接收模型产生的工具调用：

1. 模型调用以成功终态结束；
2. `finish_reason == TOOL_CALLS`；
3. `tool_calls_state == COMPLETE`；
4. 每个调用都有唯一 ID 和名称；
5. 每个 `arguments` 都是完整有效 JSON；
6. 没有发生用户取消、安全拦截、资源中断或流截断。

任何条件不满足时：

- 不执行任何 Tool Call；
- 不把部分 Tool Call 放进对话历史；
- 在用户界面或模型可读结果中说明工具调用未完成；
- 保留原始状态和脱敏审计信息。

Tool Call 的 JSON 合法但参数违反 Schema，属于 Tool 参数校验失败，应返回给模型修正，不能绕过 Tool Executor。

## 7. 展示、存储与上下文策略

用户展示、完整持久化记录和下一次模型上下文不能由同一字段直接驱动。

| 归一化结果 | 用户展示 | 持久化与审计 | 下一次上下文 | 默认恢复 |
| --- | --- | --- | --- | --- |
| `STOP` | 正常展示 | 完整保存 | 完整保存 | 结束当前轮 |
| `TOOL_CALLS` | 展示调用状态 | 完整保存 | Assistant Tool Call 与 Tool Result 严格配对 | 进入 Tool 流程 |
| `LENGTH` | 提示输出达到上限，可续写 | 保存内容并标记部分 | 用户明确续写时保留部分内容 | 不自动续写 |
| `CONTEXT_LENGTH_EXCEEDED` | 提示上下文过长 | 保存失败元数据，不伪造回复 | 不保存失败回复 | 压缩上下文后按策略重试 |
| `CONTENT_FILTER` | 提示修改输入或切换模型 | 保存拦截原因与元数据 | 不保存被拦截回复，不自动重发原输入 | 用户修改后重试 |
| `RESOURCE_EXHAUSTED` | 提示上游资源不足 | 保存元数据，不写入伪造回复 | 不保存失败回复 | 可退避重试同模型；自动降级属于后续能力 |
| `CANCELLED_BY_USER` | 显示已停止 | 保存用户输入与脱敏中断元数据 | 默认不进入；用户明确继续时才引用已确认片段 | 无 |
| `ABORTED_UPSTREAM` | 提示异常中断 | 保存中断元数据 | 默认不保存残缺正文 | 仅按连接层判断是否可安全重试 |
| `UNKNOWN` | 提示未识别状态并保留原值排障 | 完整保存原始值 | 不自动进入 | 无自动重试 |
| `ModelCallError` | 提示网络、协议或服务错误 | 保存错误分类和脱敏信息 | 不进入上下文 | 仅对明确安全错误有限重试 |

约束：

- `CONTENT_FILTER` 不得自动重发完全相同的输入。
- `LENGTH` 和 `CONTEXT_LENGTH_EXCEEDED` 不能共用恢复逻辑。
- 用户取消后的部分输出默认只用于展示和审计，不自动进入后续上下文。
- 已经完成并执行过工具的轮次，不因下一次模型调用失败而从历史中删除。
- 模型调用失败时，尚未形成完整终态的任何 Tool Call 都不得执行。

## 8. 推理历史策略

不同模型的 reasoning 回传规则由 Provider Profile 决定：

```yaml
reasoning_history:
  mode: required_with_tools
  preserve_unchanged: true
  clear_thinking_parameter: null
```

可能的模式：

- `required_with_tools`：携带工具时必须回传历史 reasoning，例如 DeepSeek 思考模式；
- `preserve_when_enabled`：由 Preserved Thinking、`clear_thinking` 等配置决定，例如 GLM/Qwen；
- `optional`：可以保留或省略；
- `never_replay`：只用于展示或审计，不回传。

规则：

- `preserve_unchanged=True` 时，Context Manager 不得改写、重排、摘要或截断这些 reasoning block；只能整体保留或整体丢弃。
- 压缩历史时，裁剪边界必须避开要求原样保留的连续 reasoning 序列。
- UI 可以隐藏或折叠 thinking 内容，但“是否展示”与“是否回传”是两个独立决策。
- Adapter 负责把领域中的 `reasoning_content` 映射到供应商请求字段，Core 不读取供应商专有参数。

## 9. 模型 Tokenizer 绑定

不能使用一个供应商的 Tokenizer 精确计算其他模型的 Token。Tokenizer 绑定：

```text
provider + model + model_version + tokenizer_version + chat_template_version
```

模型没有本地 tokenizer 时，使用按模型族标定的保守字符/词估算器，并明确标记为估算。

资源文件和 Provider Profile 配置规则见 [configuration-and-resources.md](configuration-and-resources.md)，完整请求预算、安全余量和 usage 校准见 [context-management.md](context-management.md)。

## 10. 错误与重试规则

- `AUTH`、参数错误和非重试 `SERVER` 错误不自动重试。
- `RATE_LIMIT` 在存在 `retry_after` 且任务剩余预算允许时，可延迟重试。
- `TRANSPORT` 只允许在确认请求未被服务端接受或业务明确幂等时重试。
- `INVALID_STREAM` 不把已收到的残缺 Tool Call 交给 Tool Executor。
- Tool Call 是否重试由 ToolSpec 的幂等性和执行状态机决定，不能由模型 Adapter 决定。
- 模型调用请求重试不得导致已接受的旧 Tool Call 再次执行。

默认策略由上层 Agent Loop 执行，Adapter 不自行决定重试：

- 模型客户端必须关闭 SDK 内建重试，避免供应商 SDK 与 Agent Loop 形成嵌套重放；
- `max_attempts` 限制单个已准备模型请求的总尝试次数，默认 `2`；上下文裁剪后重试视为新的请求；
- `RATE_LIMIT` 和有 `retryable=true` 的服务端错误可重试；`retry_after` 优先于指数退避，并受最大延迟限制；
- `AUTH`、协议错误和不可重试的服务端错误不自动重试；
- 已产生任何用户可见流式增量后不自动重放；
- `TRANSPORT` 默认不重试，只有显式设置 `retry_transport: true` 才允许；
- 重试失败只记录不进入上下文的错误元数据，不伪造 Assistant 回复。

任务总截止时间由 Agent Loop 管理。Adapter 接收明确的本轮剩余时间，并将其作为单次供应商请求的客户端超时；重试等待或新请求不得突破该截止时间。Adapter 不自行重置或扩大任务预算。

## 11. 与代码模块的映射

| 模块 | 职责 |
| --- | --- |
| `domain/response.py` | `FinishReason`、`OutputState`、`ModelCallError`、`ModelResponse` |
| `domain/common.py` | `Message.reasoning_content`、规范化 Tool Call |
| `adapters/` | Provider Profile 校验、流式状态机、终止原因与错误归一化、请求序列化 |
| `context/` | 按模型策略决定 reasoning、截断内容和失败轮次是否进入上下文 |
| `core/agent_loop.py` | 根据归一化结果和策略表决定展示、Tool 执行、续写或停止 |
| `context/token_counter.py` | 按模型 profile 加载 tokenizer、估算和安全余量 |
| `storage/` | 保存规范化结果、原始值、usage、部分状态和脱敏审计信息 |

## 12. 测试要求

至少覆盖：

- 每个 Provider Profile 的原始值映射、默认 `UNKNOWN` 和 `raw_finish_reason` 保留；
- 本地取消优先于 `aborted`；
- `LENGTH` 与 `CONTEXT_LENGTH_EXCEEDED` 的不同恢复；
- `CONTENT_FILTER` 不自动重发原输入；
- `sensitive`、`network_error`、`insufficient_system_resource` 的正确归一化；
- 流中既有正常终止，又测试 EOF、断线、缺少终态帧；
- usage 位于独立块和最后一个内容块两种形式；
- Tool Call 按 `index` 合并，非法/截断 Tool Call 永不执行；
- DeepSeek/GLM/Qwen 推理历史策略的保留、忽略和原样回传；
- 不同模型使用独立 tokenizer，不共享 DeepSeek tokenizer；
- `usage.prompt_tokens` 校准只在对应模型 Profile 中生效；
- `provider_metadata` 和原始错误在审计与日志中脱敏。

## 13. 官方参考

- [DeepSeek Chat Completions API](https://api-docs.deepseek.com/zh-cn/api/create-chat-completion/)
- [DeepSeek 思考模式](https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/)
- [智谱内容安全](https://docs.bigmodel.cn/cn/guide/platform/securityaudit)
- [智谱思考模式](https://docs.bigmodel.cn/cn/guide/capabilities/thinking-mode)
- [智谱对话补全 API](https://docs.bigmodel.cn/api-reference/%E6%A8%A1%E5%9E%8B-api/%E5%AF%B9%E8%AF%9D%E8%A1%A5%E5%85%A8)
- [阿里云百炼 OpenAI 兼容 Chat](https://help.aliyun.com/zh/model-studio/qwen-api-via-openai-chat-completions)

供应商字段和参数会持续更新。实现时应由 Provider Profile 的版本和契约测试约束，不应把某个日期下的取值散落硬编码在 Core 中。
