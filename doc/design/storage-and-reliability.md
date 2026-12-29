# 持久化与执行可靠性设计

> 状态：详细设计 `v1.0.3`  
> 日期：`2026-12-29`  
> 适用模块：`storage/`、`tools/executor.py`、审批/审计持久化和启动恢复

## 1. 职责边界

Storage 负责：

- 数据库连接、事务和 schema 迁移；
- 会话、消息、Tool Execution、Skill 调用、审批和审计持久化；
- Repository 接口和 ORM 映射；
- 崩溃恢复所需的状态与关联信息。

Storage 不负责：

- 决定是否授权；
- 创建或终止沙箱；
- 组装模型上下文；
- 直接运行外部副作用。

Repository 是其他模块访问持久化数据的唯一入口。

在持久化 Storage 尚未实现的阶段 3，允许定义 Repository Protocol 和仅用于契约/单元测试的 In-Memory 实现；这些桩不得用于真实高风险执行。

## 2. 数据库与部署边界

第一版使用 SQLite：

- 单进程、单实例、每个数据目录一个写入者；
- 启动时持有 `data/agent.lock`；锁不可获取时失败关闭，不能在另一实例运行时执行崩溃恢复；
- 启用 WAL；
- 设置合理 `busy_timeout`；
- 尽量缩短写事务；
- 不在数据库事务中等待模型 API、用户审批或 Docker 命令；
- 审批消费、Execution 预留、状态转换使用条件更新或乐观锁；
- 必要的数据库写入先提交，再产生无法回滚的外部副作用。

`owner_instance_id`、`lease_expires_at` 和 `execution_id` 用于崩溃恢复和未来演进，不代表第一版支持多实例。

多实例必须：

- 迁移到 PostgreSQL 或等价共享事务存储；
- 使用共享租约、心跳、任务所有权和条件更新；
- 使用可查询、可恢复的共享沙箱后端；
- 完成分布式锁和恢复测试。

仅给 SQLite 增加租约字段不能获得多实例安全性。

## 3. 迁移策略

- 使用版本化的向前迁移；
- 如果使用 SQLAlchemy，统一选择 Alembic，不混用手写版本表；
- 启动时检查 schema 版本，不兼容时失败关闭；
- 破坏性迁移前备份数据库；
- 默认禁用自动降级，恢复使用备份或明确人工步骤；
- Expand-and-Contract 留给未来滚动升级，不要求第一版单机 SQLite 实现。

## 4. 核心表与约束

### 4.1 消息

- `messages` 保存完整上下文所需消息；
- Assistant `tool_calls` 与对应 Tool Result 必须顺序和配对完整；
- 状态变更使用事务；
- 一次消息追加与关联执行记录更新不可部分成功。

### 4.2 Tool Execution

`tool_executions` 至少保存：

- `execution_id`
- `task_id`、`conversation_id`
- 工具名称、规范化参数摘要
- `logical_call_id`、`idempotency_key`
- `model_tool_call_id`，仅用于与 Assistant Tool Call 和 Tool Result 配对
- 审批引用
- `backend_type`
- `backend_execution_id`
- `backend_labels`
- 状态和状态转换历史
- 尝试次数
- 执行开始和结束时间
- 执行结果或错误摘要

`result_summary` 只能保存经过 Output Guard 处理后的短摘要，长度上限为 512 字符。完整输出进入受控输出层或模型消息，不默认复制到 Execution 表。失败路径的 `error`、Tool Result 可见文本和摘要都使用同一脱敏规则。

### 4.3 审批

`approval_requests` 保存：

- `approval_id`
- 唯一的 `execution_id`
- `approval_fingerprint`
- `status`
- `approved_by`
- `approved_at`
- `expires_at`
- `consumed_at`

审批与 Execution 一对一。消费、Execution 预留和执行前校验保持一致。

SQLite 持久化 `approved_by`、`approved_at`、`expires_at` 和 `consumed_at`。消费使用带状态、绑定信息和过期时间的条件更新；命中过期记录时先提交 `EXPIRED` 状态，再拒绝本次执行。

### 4.4 Skill 调用

`skill_invocations` 保存：

- Skill 来源、版本、manifest 哈希；
- 调用模式；
- 任务和 execution 关联；
- 脚本路径和执行结果摘要。

### 4.5 审计

- 追加式写入；
- 保存 decision、reason、`policy_version`、`trace_id`/`span_id`、后端、沙箱标识和结果摘要；
- 高风险执行前审计必须在副作用前成功提交；
- 不保存 API Key、令牌、完整密钥或敏感内容；
- 不复制完整敏感输出。

## 5. 外部执行状态机

数据库事务只能保证内部一致，不能原子回滚 Docker、文件写入和外部命令。因此每次工具执行使用持久化状态机。

### 5.1 状态

| 状态 | 含义 |
| --- | --- |
| `PENDING` | 请求已创建，尚未完成授权和准备 |
| `AUTHORIZED` | 已通过授权、审批、需求编译和后端能力检查 |
| `EXECUTING` | 执行预留和执行前审计已提交，外部副作用可能开始 |
| `SUCCEEDED` | 已明确确认成功 |
| `FAILED` | 已明确确认失败或返回失败结果 |
| `UNKNOWN` | 无法确认是否产生副作用 |
| `DENIED` | 授权或审批拒绝 |
| `CANCELLED` | 确认未开始，或确认外部进程已停止 |

### 5.2 允许转换

```text
PENDING -> AUTHORIZED -> EXECUTING -> SUCCEEDED / FAILED / UNKNOWN
PENDING -> DENIED / CANCELLED
AUTHORIZED -> CANCELLED
EXECUTING -> CANCELLED（确认外部进程已停止）或 UNKNOWN
UNKNOWN -> SUCCEEDED / FAILED / CANCELLED（取得确定证据后）
```

状态只能向前；恢复时不能从终态回到执行中。

### 5.3 持久化与关联

每次执行至少记录：

- `execution_id`；
- `task_id`、`conversation_id`、工具名称；
- `logical_call_id`、`model_tool_call_id`、`idempotency_key`、规范化参数摘要；
- 策略版本、执行模式；
- 审批引用；
- `backend_type`、`backend_execution_id`、`backend_labels`；
- 执行实例、租约/心跳和过期时间；
- 开始/结束时间、转换历史；
- 目标路径、预期哈希或容器标签等恢复信息。

### 5.4 写入与恢复流程

1. 先持久化 `PENDING`；
2. 授权、审批和约束编译后转为 `AUTHORIZED`；
3. 产生副作用前，创建预留、写入执行前审计和 `EXECUTING`；
4. 创建外部资源前确定标签：
   - `agent.execution_id`
   - `agent.task_id`
   - `agent.conversation_id`
5. 创建后端实例后立即记录 `backend_execution_id`，但不假设一定成功写入；
6. 执行完成后写入 `SUCCEEDED` 或 `FAILED`；
7. 启动时扫描未完成的 `EXECUTING`、超时状态和 `UNKNOWN`；
8. 优先按 `execution_id` 标签查询后端容器、输出或目标状态；
9. 取得确定证据后恢复状态并清理残留；
10. 不能确认时保持或转为 `UNKNOWN`。

恢复清理必须尊重执行租约或宽限期。另一个实例租约有效时不得当作孤儿强制删除。

单机实现启动恢复时：

- 仅 `EXECUTING -> UNKNOWN`，不自动转为成功或重新执行；
- 如果会话中存在未配对的 Tool Call，追加固定的“结果未知/不会自动重试”Tool Result；
- 已记录为成功但 Tool Result 未落库时，同样只补全“结果丢失”说明，不重新执行；
- 恢复过程必须幂等，重复启动不得产生重复 Tool Result。

### 5.5 幂等与自动重试

- Tool Executor 在接受逻辑 Tool Call 时生成并保存 `logical_call_id`；
- 同一调用的技术重试复用 `logical_call_id`；
- 两个独立但参数相同的调用使用不同 `logical_call_id`；
- `idempotency_key` 绑定作用域、`logical_call_id`、工具名和参数摘要，不能只用参数哈希；
- 只有 `ToolSpec.idempotent=True`、后端真正支持幂等语义且目标状态验证通过时才可复用；
- `UNKNOWN` 不能因存在幂等键就自动重试。

支持幂等创建的后端使用 `execution_id` 或确定性资源名。名称冲突时查询已有资源，不重复创建。

## 6. 本地文件确定性

- 写入优先使用受控临时文件、校验后原子替换；
- 记录必要的目标前置/后置哈希；
- 删除、追加和任意外部命令不能普遍视为幂等；
- 恢复时可验证目标状态，但无法证明无副作用时保持 `UNKNOWN`。

## 7. 超时与外部状态

- 超时不等于操作未发生；
- 无法确认停止或副作用完成时进入 `UNKNOWN`；
- 外部进程停止确认后才能进入 `CANCELLED`；
- 执行后审计失败时标记结果未确认，并阻止后续高风险执行。

## 8. 测试要求

- Repository 事务和消息配对完整性；
- schema 版本检查和迁移失败关闭；
- 状态机所有合法/非法转换；
- 审批消费、Execution 预留和执行前审计一致性；
- `EXECUTING`/`UNKNOWN` 启动恢复；
- 按标签查询、租约、宽限期和孤儿清理；
- `logical_call_id` 和幂等键作用域；
- `UNKNOWN` 不自动重试；
- SQLite WAL、`busy_timeout` 和并发条件更新。
