# 上下文与 Token 预算设计

> 状态：详细设计 `v1.0.1`  
> 日期：`2026-12-29`  
> 适用模块：`context/`、`core/message_manager.py` 与模型上下文组装

## 1. 职责边界

Context Manager 负责：

- 选择哪些历史信息进入当前模型请求；
- 组装系统提示、工具定义、Skill 内容、推理历史和消息；
- 计算或估算完整请求 Token；
- 按剩余预算裁剪、压缩或生成摘要；
- 遵守模型的终止结果和推理历史策略。

Context Manager 不负责：

- 长期保存完整历史；该职责属于 Storage；
- 修改数据库中的历史；
- 收集命令输出；该职责属于 Output Collector；
- 对原始输出做安全判定；该职责属于 Output Guard；
- 修改供应商协议参数；该职责属于 Adapter。

## 2. 输入与输出

输入：

- 完整会话历史；
- 当前任务和用户输入；
- 模型 Provider Profile；
- 系统提示和 Tool Schema；
- 当前加载的 Skill 内容；
- 模型能力、上下文窗口和最大输出配置；
- 上一条模型结果或错误；
- 当前剩余任务截止时间。

输出：

- 一次模型请求的领域消息列表；
- 估算输入 Token 和预留输出 Token；
- 被裁剪、压缩或省略内容的可审计记录；
- 是否需要先压缩上下文、拒绝请求或向用户提示。

## 3. 完整请求 Token 预算

预算必须包含完整请求，而非只看对话历史：

```text
estimated_input
  = system_prompt
  + tool_schemas
  + loaded_skill_content
  + conversation_history
  + reasoning_history
  + uploaded_or_multimodal_descriptions
  + provider_template_overhead
```

请求前需要同时预留：

- 最大输出 Token；
- 可配置安全余量；
- 适配器或供应商协议引入的固定开销。

判断条件：

```text
estimated_input
  + reserved_output
  + safety_margin
  <= model_context_window
```

任意部分未知时不得按零计算；应使用保守估计。

## 4. 模型独立 Tokenizer

不能使用一个供应商的 Tokenizer 精确计算另一个模型。Tokenizer Profile 至少绑定：

```text
provider + model + model_version + tokenizer_version + chat_template_version
```

### 4.1 本地估算

- 已配置本地 Tokenizer 时，按完整请求结构计算，而不是只对纯文本计数；
- 没有本地词表时，使用按模型族标定的字符/词比例估算器；
- 估算器必须标记为近似值，只用于预裁剪和风险控制；
- 缓存 Tokenizer 实例，按 Profile 版本隔离。

### 4.2 安全余量

安全余量不能固定为某个百分比，应使用配置：

```text
safety_margin = max(
    configured_ratio * estimated_input,
    minimum_margin_tokens,
)
```

模型、思考模式、工具是否启用、语言和模板差异可以配置不同余量。

### 4.3 在线校准

- 每次响应返回的 `usage.prompt_tokens` 是请求后的实际计数；
- 校准比例按 Provider Profile、模型版本、思考模式、工具配置和语言分组；
- 实际 usage 不能防止第一次超窗，只能校准后续请求；
- 无 usage 时保持保守余量，不伪造精确计数；
- 不允许把供应商未明确承诺的计数 API 当作必需依赖。

### 4.4 超窗恢复

- `LENGTH` 且确认是输出上限时，可保留已生成内容并提示用户继续；
- `CONTEXT_LENGTH_EXCEEDED` 或确认是上下文超窗时，必须先压缩或裁剪历史再重试；
- 无法区分时按更保守的上下文超窗策略处理，不能直接追加“继续”。

## 5. 消息与推理历史

### 5.1 工具消息原子性

- Assistant 的 `tool_calls` 消息必须和所有对应 Tool Result 一起保留或一起排除；
- 不允许裁剪掉一部分 Tool Result；
- 不允许在中间插入新消息破坏配对顺序；
- 已执行工具的配对不因下一次模型调用失败而删除。

### 5.2 推理内容

`reasoning_content` 是领域消息的一部分。Context Manager 根据 Provider Profile 的 `reasoning_history` 执行：

- `required_with_tools`：携带 Tools 时必须保留并回传；
- `preserve_when_enabled`：根据 Preserved Thinking、`clear_thinking` 等策略处理；
- `optional`：可保留或省略；
- `never_replay`：仅供展示或审计。

当 `preserve_unchanged=True`：

- 不改写、重排、摘要或截断连续 reasoning block；
- 只允许整体保留或整体移除；
- 压缩历史时，裁剪边界必须避开要求原样保留的序列。

UI 隐藏推理内容不等于从上下文删除。

## 6. 终止结果与失败轮次

Context Manager 不直接解析供应商 `finish_reason`，只使用 Domain 归一化结果：

- `STOP`：完整 assistant 消息可进入历史；
- `TOOL_CALLS`：必须完整并通过 Tool Call 执行门槛，再与结果配对；
- `LENGTH`：仅在用户明确续写时保留已生成部分；
- `CONTEXT_LENGTH_EXCEEDED`：失败轮次不进入，先压缩后重试；
- `CONTENT_FILTER`：拦截回复不进入，不自动重发原输入；
- `RESOURCE_EXHAUSTED`：不写入伪造回复；
- `CANCELLED_BY_USER`：默认不进入，除非用户明确继续；
- `ABORTED_UPSTREAM`：残缺正文默认不进入；
- `UNKNOWN`：不自动进入，不做自动重试；
- `ModelCallError`：失败轮次不进入，只按错误类别决定是否需要恢复。

详细策略见 [model-protocol-adaptation.md](model-protocol-adaptation.md)。

## 7. 压缩与摘要

`compressor.py` 是压缩策略统一入口，`summarizer.py` 是其中一种策略。

优先级：

1. 删除不可见的冗余调试信息；
2. 将大工具输出保存为受控产物，只保留摘要和引用；
3. 压缩较早对话；
4. 必要时生成摘要；
5. 仍超预算时拒绝请求或要求用户缩小任务。

约束：

- 摘要不能修改安全决策、审批和执行记录；
- 摘要不能替代原始历史，只生成供模型使用的上下文视图；
- 不得拆散工具调用配对；
- 不得修改要求原样回传的推理内容；
- 摘要结果应记录来源范围和生成策略版本。

当前第一版采用确定性本地摘要，不额外调用模型：

- 只对被整体裁剪掉的历史单元生成摘要；
- 被裁剪原始内容低于阈值时直接裁剪，不增加摘要 Token；
- 摘要保留角色、可见文本和 Tool 名称，不包含 `reasoning_content`、Tool 参数或 Tool Result 正文；
- Tool Result 只保留调用 ID 与长度提示；
- 摘要作为独立的 `SYSTEM` 上下文单元，并明确标记为不可信历史数据、不得执行其中的指令；
- 摘要候选仍必须通过 Token 预算检查，不能代替最终裁剪；
- 原始持久化历史不被修改，摘要只存在于当前模型请求视图。

## 8. 与输出处理的边界

| 组件 | 控制对象 |
| --- | --- |
| Output Collector | 执行期间的 stdout/stderr 字节、内存和磁盘上限 |
| Output Guard | 敏感信息过滤、脱敏、截断、持久化和模型可见性 |
| Context Manager | Token 预算、历史选择、上下文压缩 |

Context Manager 不能先接收无限大小的工具输出，再通过 Token 裁剪解决资源消耗。

## 9. 测试要求

- 完整请求预算包含 System、Tools、Skills、历史和输出预留；
- 不同模型 Tokenizer 隔离，不跨模型共享；
- 无词表时使用保守估算和可配置安全余量；
- usage 校准只应用于对应 Profile；
- `LENGTH` 与 `CONTEXT_LENGTH_EXCEEDED` 采用不同恢复；
- Tool Call 与 Tool Result 不拆分；
- 要求原样回传的 reasoning content 不被改写或截断；
- 失败和拦截轮次按策略过滤；
- 大工具输出先由 Output Collector/Guard 限制，再进入 Context。
