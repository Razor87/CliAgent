# 工具管理与执行流程设计

> 状态：详细设计 `v1.0.9`  
> 日期：`2026-12-29`  
> 适用模块：`tools/`、`core/agent_loop.py` 与 Tool/Execution 协作

## 1. 职责边界

Tool 负责：

- 声明能力、参数 Schema 和资源需求；
- 校验输入格式；
- 构造可信执行请求；
- 提供本地安全实现或接入 Sandbox Runner。

Tool 不负责：

- 决定是否授权；
- 直接控制安全策略；
- 绕过 Sandbox 执行外部程序；
- 持久化数据库；
- 修改模型上下文。

## 2. ToolSpec

`ToolSpec` 是工具定义的唯一事实来源，至少包含：

- `name`、`description`；
- 参数 JSON Schema；
- 执行位置：`LOCAL`、`SANDBOX`，后续可扩展 `REMOTE`；
- 执行函数或后端请求构造器；
- 风险等级；
- 所需权限和资源范围；
- `CapabilityDemand`：最小写入、网络、运行环境和资源需求；
- 可选偏好和默认约束；
- 幂等性、结果验证方式和重试策略。

Registry 从 `ToolSpec` 生成发送给模型的 Tool Schema，实现和 Schema 不能分两处维护。

模型不能通过参数指定：

- 沙箱后端；
- 镜像；
- 宿主机挂载路径；
- 网络模式；
- 运行用户或 Capabilities；
- 安全策略或授权范围。

## 3. 内置工具

### 3.1 本地文件工具

包括读取、写入、补丁、删除、目录查询和文件搜索。

- 每次真实访问前必须通过 Security 和 Resource Guard；
- 单文件和高风险删除按策略审批；
- 本地写入优先使用受控临时文件和原子替换；
- 不能只做字符串前缀检查。

`search_files` 提供字面量文本搜索：

- 只遍历授权工作区内的目录；
- 每个目录和文件访问继续经过 Resource Guard；
- 跳过符号链接、硬链接、特殊文件、二进制内容以及常见依赖/缓存目录；
- 限制目录数、文件数、单文件读取上限、匹配数量、单行长度和总输出长度；
- 不支持多行或正则表达式查询，避免不可控回溯和语义歧义；
- 匹配结果仍经过 Output Guard 后才进入模型上下文。

`inspect_project_compose` 是只读计划工具：

- 不调用 Docker 或 Docker Compose；
- 输出服务、固定镜像、依赖关系、环境变量键名和策略问题；
- 不返回环境变量值或凭据；
- `policy_compatible` 只用于静态规划，不构成服务启动授权；
- 实际服务启动必须由独立高风险工具、逐次授权、资源限制和清理流程完成。

`start_project_service` 是最小受控启动工具：

- ToolSpec 固定为 `EXECUTE`、`HIGH` 风险和 `requires_approval=true`；
- 参数只允许 `service` 和可选 `compose_file`，模型不能传入 Docker 后端、网络、卷、端口、Capabilities 或用户；
- 资源解析阶段先完成 Compose 静态策略检查，不兼容的服务在审批前失败；
- Handler 只将已解析的可信运行规格交给 Sandbox Runner；
- 返回服务列表、各容器 ID 和任务网络名，不返回 Environment 值；
- 默认按拓扑顺序启动目标及其传递 `depends_on`；可显式关闭依赖启动；
- 支持 `service_started`、`service_healthy` 和 `service_completed_successfully`；health 条件要求显式 healthcheck，未实现条件在审批前失败；
- `service_healthy` 服务在启动后按任务剩余预算等待 Docker health status；
- `service_completed_successfully` 按任务剩余预算等待容器退出，仅 exit code 0 允许继续；
- 服务重启策略仅允许有界 `on-failure:N`（`N=1..5`）或禁用，必须通过 Compose 静态检查；
- 健康失败或任一后续服务启动失败时，回滚本次新启动的服务。

### 3.2 受控命令工具

Shell 和 Python 统一由 `run_command` 暴露，实现在 `builtin/command_tools.py`。

- 工具只构造执行请求，不调用宿主机 `subprocess`；
- 优先使用参数数组，不隐式经过 Shell；
- Shell 语法必须作为单独高风险模式明确记录；
- Python 脚本作为 `run_command` 的受控执行形式；
- 所有命令进入 Sandbox Runner。

禁止：

```python
subprocess.run(model_generated_command, shell=True)
```

## 4. 完整执行流程

1. Agent Loop 验证模型返回了完整成功的 `TOOL_CALLS` 结果，否则不进入 Tool Executor。
2. 查询 `ToolSpec`。
3. 校验参数并规范化为 `Action`、`ResourceSet` 和 `CapabilityDemand`。
4. Security Manager 返回 `AuthorizationCeiling`、拒绝或审批请求。
5. `require_approval` 进入两阶段审批。
6. 审批通过后重新校验审批状态、绑定、策略版本、参数和资源；重新解析的 `ResourceSet` 必须与审批时一致，包括文件内容哈希。
7. SandboxPolicy 或本地约束编译器在授权上限内编译最终 `ExecutionConstraints`。
8. 检查执行后端能否完整落实全部必选约束。
9. 高风险操作创建执行预留并持久化执行前审计。
10. Tool Executor 调度本地工具或 Sandbox Runner。
11. 本地工具访问前再次执行 Resource Guard；Sandbox Runner 落实隔离。
12. 收集执行结果，经 Output Guard 处理模型可见内容。
13. 持久化执行结果和执行后审计，再返回 Agent Loop。

Security Manager 不调用工具；Tool Executor 负责协调执行并保证约束落实。

本地文件、`isolated_copy` 和 `workspace_write` 的边界见 [security-and-sandbox.md](security-and-sandbox.md)。

## 5. 审批、执行与状态机

每次工具调用对应一个 `execution_id`。审批默认与 Execution 一对一：

```text
PENDING -> APPROVED -> CONSUMED
PENDING -> REJECTED / EXPIRED
```

重试必须创建新 Execution；如仍需要审批，必须重新获得审批。

执行状态机、`UNKNOWN`、恢复、幂等键和数据库事务边界由 [storage-and-reliability.md](storage-and-reliability.md) 定义。

## 6. 大模型 Tool Call 完整性

以下情况不得执行任何 Tool Call：

- 流式输出未正常终结；
- 终止原因不是成功 `TOOL_CALLS`；
- Tool Call 只收到部分分片；
- 缺少 ID、名称或参数；
- 参数不是完整合法 JSON；
- 发生取消、安全拦截或资源中断。

完整规则见 [model-protocol-adaptation.md](model-protocol-adaptation.md)。

## 7. 超时与取消

| 层级 | 职责 |
| --- | --- |
| Agent Loop | 任务总截止时间、剩余预算、取消信号 |
| Adapter | 模型连接与响应超时，遵守上层截止时间 |
| Tool Executor | 单次 Tool Call 截止时间 |
| Sandbox Runner | 命令执行超时和进程组终止 |
| Sandbox Manager | 沙箱最大存活、空闲超时、租约 |
| Approval Manager | 审批等待和过期 |

规则：

- 下层使用 `min(本层超时, 上层剩余时间)`；
- 超时不等于副作用未发生；
- 取消/超时信号向下传播；
- 无法确认外部进程已停止时进入或保持 `UNKNOWN`；
- 可能产生副作用的请求不因超时盲目重发。

单机实现使用单调时钟 `TaskBudget`，由 Agent Loop 创建并放入 `ToolContext`：

- 模型请求使用剩余时间作为客户端超时；
- 模型重试等待不得跨过任务截止时间；
- 授权、审批和实际工具执行前都重新检查预算，已耗尽则取消且不产生新副作用；
- Sandbox 命令使用 `min(命令超时, 任务剩余时间)`；
- 镜像构建使用 `min(构建超时, 任务剩余时间)`；
- 命令因超时被终止时，副作用是否存在无法确认，Execution 进入 `UNKNOWN`，不得自动重试；
- 本地取消令牌优先于上游返回的中断原因。

## 8. 本地与沙箱执行路径

| 操作 | 推荐路径 |
| --- | --- |
| 文件读取 | 本地文件工具 + Resource Guard |
| 单文件写入/补丁 | 本地文件工具 + 授权 + Resource Guard |
| 删除/覆盖 | 本地文件工具 + 独立授权/审批 |
| 批量修改但不直接写入宿主 | `isolated_copy` + 差异审核 |
| 精确应用批量差异 | 本地受控文件工具逐项校验 |
| Shell、Python、测试和构建 | `run_command` + Sandbox Runner |
| 用户明确要求直接修改宿主项目 | 本地受控工具，或明确授权的 `workspace_write` |

## 9. 多调用顺序

第一版按模型返回顺序串行执行 Tool Call。后续并行执行时必须：

- 保持每个结果与 `tool_call_id` 的确定关联；
- 不同时修改存在依赖关系的同一资源；
- 仍逐次执行授权和幂等规则；
- 结果写入顺序与模型调用顺序可复现。

## 10. 测试要求

- ToolSpec 是 Schema 唯一来源；
- 参数校验、规范化和错误返回；
- 本地/沙箱执行路径矩阵；
- 不完整 Tool Call 永不执行；
- 命令工具不调用宿主机执行器；
- 审批、执行前审计、后端能力检查和执行顺序；
- 分层超时和取消传播；
- `UNKNOWN` 不自动重试。
