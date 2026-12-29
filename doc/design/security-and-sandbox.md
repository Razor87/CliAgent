# 安全管理与沙箱执行设计

> 状态：详细设计 `v1.0.11`  
> 日期：`2026-12-29`  
> 适用模块：`security/`、`sandbox/`、`tools/executor.py` 和 `config/security.yaml`、`config/sandbox.yaml`

## 1. 目标与原则

Security 与 Sandbox 分离：

- Security 决定“能不能做，以及授权上限和强制约束”；
- Sandbox 决定“如何在受限环境中落实最终运行规格”；
- Tool Executor 协调执行；
- 授权通过不代表可在宿主机无约束执行；
- 进入沙箱也不代表自动获得授权。

核心原则：

1. 默认拒绝；
2. 最小权限；
3. 每次 Tool Call 重新授权；
4. 参数级和资源级授权；
5. 执行位置与授权分离；
6. 工作区边界明确；
7. 失败关闭；
8. 审批绑定具体操作和执行；
9. 决策、审批和执行可审计；
10. Dockerfile、Compose、脚本和依赖安装都视为不可信输入。

## 2. Security 模块

### 2.1 文件职责

| 文件 | 职责 |
| --- | --- |
| `types.py` | Subject、Action、Resource、ResourceSet、AuthorizationRequest、Decision、ApprovalRequest |
| `manager.py` | 统一授权入口，生成 `AuthorizationCeiling`，复核审批 |
| `policy.py` | 默认拒绝、工作区授权、敏感资源规则和工具策略 |
| `approval.py` | 审批请求、Canonical JSON 指纹、核对与消费 |
| `resource_guard.py` | 本地文件真实访问前的路径与资源限制 |
| `output_guard.py` | 原始/日志/模型输出分级、脱敏、截断和摘要 |
| `audit.py` | 通过注入接口记录决策、审批、执行前屏障、结果和失败 |

初期采用简单默认拒绝加白名单。多用户、组织权限或复杂环境属性出现后，再评估 RBAC、ABAC。

### 2.2 核心数据结构

- `Subject` 记录实际主体、任务和委托关系；Agent 不自动继承用户全部权限。
- `Action` 描述动作和工具，但不能只依赖工具名称。
- `Resource` 使用规范化路径、类型、工作区、符号链接、敏感级别等属性。
- 请求使用 `ResourceSet`，支持补丁、复制、移动、递归删除和命令作用域。
- 敏感级别由程序策略确定，不能由模型填写。
- `AuthorizationCeiling` 是授权上限，包含允许的工作区模式、网络范围、权限、资源上限、挂载范围和输出限制。
- 未知字段、非法组合、缺少默认拒绝依据时不允许执行。

### 2.3 授权与审批流程

```text
模型提出 Tool Call
       |
       v
Tool Executor 查询 ToolSpec、校验参数、规范化 Action / ResourceSet
       |
       v
SecurityManager.evaluate()
       +-- DENY
       +-- REQUIRE_APPROVAL + ApprovalRequest
       +-- ALLOW + AuthorizationCeiling
       |
       v
用户审批（如需要）
       |
       v
重新校验审批、策略版本、参数和当前资源
       |
       v
SandboxPolicy 在授权上限内编译 CapabilityDemand
       |
       v
Tool Executor 确认后端可落实，再进入执行前审计与执行
```

Security Manager 不导入 Tool Registry、Tool Executor 或 Sandbox，也不直接执行。

### 2.4 审批绑定

审批与 Execution 一对一：

审批默认带 TTL：

- `security.approval.expire_after_seconds` 在创建 `ApprovalRequest` 时转成绝对 `expires_at`；
- 过期时间不进入审批指纹，不因展示或序列化差异破坏绑定；
- 消费必须在同一条件更新中校验 `status=APPROVED`、Execution、指纹和未过期；
- 已批准但过期的审批转为 `EXPIRED`，不得执行；
- 审批过期、消费失败和仓库不可用都取消 Execution 并记录审计事件。

```text
approval_id
execution_id
approval_fingerprint
status
approved_by
approved_at
expires_at
consumed_at
```

状态：

```text
PENDING -> APPROVED -> CONSUMED
PENDING -> REJECTED / EXPIRED
```

规则：

- 一个审批最多授权一个 `execution_id`；
- 重试创建新的 Execution，必要时重新审批；
- `APPROVED` 不等于可直接执行，仍需重新校验和消费；
- 消费、Execution 预留和执行前审计保持一致。

### 2.5 审批指纹

输入至少包含：

- `fingerprint_version`
- `execution_id`
- `tool_name`
- `normalized_action`
- `normalized_args`
- `normalized_resources`
- `subject_id`
- `task_id`
- `policy_version`

编码规则：

- UTF-8 Canonical JSON；
- 字典键排序、固定分隔符、无多余空白；
- 显式写入规范化默认值；
- 拒绝 `NaN`、`Infinity`；
- 路径和资源先规范化，集合稳定排序；
- 时间戳、随机数等不稳定字段不进入。

对字节计算 SHA-256。该值用于绑定一致性，不等同于防篡改签名；数据库边界不可信时使用 HMAC 或服务端签名。规则变化时提升 `fingerprint_version`。

### 2.6 Resource Guard

本地文件工具在每次真实访问前执行：

- 规范化绝对路径；
- 检查工作区和允许根目录；
- 防止 `../`、符号链接、硬链接和特殊文件逃逸；
- 防止检查后目标被替换的 TOCTOU；
- 递归操作保持在授权范围内；
- 高风险写入、覆盖和删除按策略审批。

审批后、执行前必须重新调用资源解析器并比较完整 `ResourceSet`：

- 文件资源规范化对象包含可选 `content_hash`；
- 删除和覆盖目标在解析时计算 SHA-256，文件被替换、删除或内容变化时审批失效；
- Compose 启动除校验计划外，还把 Compose 文件内容哈希纳入审批指纹；
- 重新解析结果与审批时不一致时，Execution 进入 `CANCELLED`，`error=resource_changed`；
- 已批准但尚未消费的审批转为 `EXPIRED`，不能继续使用。

本地工具优先使用安全打开方式、目录句柄、受控临时文件和原子替换。不能只做字符串前缀检查。

当前实现约束：

- 从授权根目录开始逐级使用 `dir_fd` 和 `O_NOFOLLOW` 打开路径；
- 读取使用已打开文件描述符的 `fstat` 再次确认普通文件；
- 普通文件 `st_nlink > 1` 时拒绝读取、覆盖和删除；
- 目标在规范化和实际打开之间被替换为符号链接或硬链接时，在打开阶段失败关闭；
- 写入使用同目录临时文件、`fsync` 和 `os.replace`，不跟随目标链接。

### 2.7 执行前审计屏障

以下操作必须先把必要审计记录持久化，再产生副作用：

- 文件删除；
- 高风险命令；
- 审批消费；
- 沙箱创建；
- 镜像构建。

必需审计失败时 fail closed。普通只读操作是否允许在审计暂不可用时继续，由策略明确配置。

执行后审计失败不能假定操作未发生，应标记结果未确认并阻止后续高风险操作继续。

审计记录：

- 追加式写入；
- 保存 decision、reason、policy_version、trace/span、后端、沙箱 ID 和结果摘要；
- 不保存 API Key、令牌、完整密钥或敏感文件内容；
- 不复制完整敏感输出。

### 2.8 模型数据出口

远程模型是潜在数据出口：

- `network: none` 只能限制沙箱主动联网；
- Tool Result 会进入下一次模型请求；
- 敏感文件读取必须授权并提示模型接收方；
- Output Guard 对模型可见内容脱敏和截断；
- Output Guard 不是绝对保证，首要原则是不要把秘密放入沙箱或上下文。

## 3. Sandbox 模块

### 3.1 文件职责

| 文件 | 职责 |
| --- | --- |
| `types.py` | SandboxSpec、SandboxPolicy、SandboxPlan、SandboxResult |
| `policy.py` | 在授权上限内编译能力需求和默认值，生成最终 ExecutionConstraints |
| `runner.py` | Tool Executor 的可信统一执行入口 |
| `manager.py` | 任务级生命周期、标签、复用、取消、孤儿清理 |
| `workspace.py` | 只读挂载、可写挂载、过滤副本、差异应用 |
| `image_resolver.py` | 选择允许的执行镜像 |
| `image_manager.py` | 校验、缓存、拉取或受控构建镜像，记录 digest |
| `output_collector.py` | 流式收集和限制 stdout/stderr |
| `backends/base.py` | 后端统一接口 |
| `backends/docker.py` | 将最终规格落实为受限 Docker 操作 |

外部命令统一通过 `run_command` 进入 Sandbox Runner。模型不能直接调用 Docker、选择镜像、挂载路径或放宽参数。

### 3.2 授权上限、能力需求与编译

1. `AuthorizationCeiling`：Security 给出的授权上限和强制约束；
2. `CapabilityDemand`：ToolSpec 的硬需求和可选偏好；
3. `Compile`：SandboxPolicy 在授权上限内编译成不可变 `ExecutionConstraints`。

规则：

- 必需能力超出授权上限：拒绝；
- 强制限制冲突：拒绝；
- 未知约束或后端不支持：拒绝；
- 可选限制取更严格值；
- 资源硬最小需求不能超过上限；
- Backend 不再自行解释或放宽约束。

| 约束 | 编译规则 |
| --- | --- |
| 网络 | 上限禁止而 Tool 必须联网时拒绝；只有上限允许且需要或明确启用时开启 |
| 网络目标 | 上限和策略允许集合的受控交集 |
| 挂载/工作区 | 从授权允许的模式和根目录中选择满足硬需求的方案，不按枚举排序 |
| 环境变量 | 不继承宿主；只应用显式非敏感白名单 |
| CPU/内存/时间/进程/磁盘/输出 | 先验证硬最小需求 <= 上限，最终上限取各上限/默认值最小值 |
| 只读根文件系统/禁止提权/非 root | 任一强制来源要求收紧即生效 |
| Capabilities | 只允许授权集合中的共同部分 |
| 代理/认证扩展 | 不扩大上限且彼此兼容时才可编译 |

### 3.3 工作区模式

| 模式 | 典型任务 | 真实边界 |
| --- | --- | --- |
| `read_only` | 分析、审查、只读检查 | 禁止写入，但可读取全部已挂载文件 |
| `isolated_copy` | 测试、构建、安装依赖、不可信代码、修改预览 | 在过滤副本中执行，不直接修改宿主；差异经审核后应用 |
| `workspace_write` | 用户明确要求直接修改本地项目 | 容器可修改整个挂载范围，无法逐文件拦截 |

约束：

- 没有适用于所有命令的统一默认模式；
- 只读分析使用 `read_only`；
- 测试、构建、依赖安装优先 `isolated_copy`；
- 临时缓存可写 `/tmp`，不自动回写宿主项目；
- 副本需要过滤规则、大小限制和磁盘配额；
- `workspace_write` 必须明确授权；
- `read_only` 不保证保密；
- 需要逐文件敏感控制时，用过滤后的 `isolated_copy` 再经本地工具应用差异；
- 实际挂载范围就是命令文件权限边界。

不同操作选择本地受控工具、`isolated_copy` 还是 `workspace_write` 的执行路径矩阵由 [tools-and-execution.md](tools-and-execution.md) 统一维护。

### 3.4 生命周期与复用

默认 Task-scoped Sandbox：

- 一个任务可复用同一沙箱以安装依赖、构建和测试；
- 不同任务或用户之间不复用；
- 沙箱复用不代表授权复用；
- 每次 Tool Call 重新经过 Security；
- 任务完成、失败、取消时 finally 清理；
- 设置最大存活和空闲超时；
- 启动时扫描并清理过期或遗留资源；
- 超时终止完整进程组/容器；
- 执行租约和宽限期用于避免误清理活跃任务。

### 3.5 镜像与构建

- 优先预配置、受信任、固定 digest 的开发镜像；
- 镜像构建本身是高风险不可信代码执行，需单独授权、执行前审计和资源限制；
- 标签只用于解析，运行记录锁定 digest；
- Dockerfile、Compose、构建脚本和依赖安装均为不可信输入；
- 构建在受控隔离 Builder、rootless BuildKit 或远程构建环境执行；
- 过滤构建上下文，排除 `.env`、SSH、凭据和宿主配置；
- 禁止 privileged、Docker Socket、额外宿主目录、设备和额外 Capabilities；
- 构建默认断网，依赖下载使用明确授权的 Registry/代理；
- 构建日志截断和脱敏；
- 基础与最终镜像记录来源和 digest；
- 最终镜像必须来自允许 Registry 并通过策略校验；
- Compose 不能直接 `docker compose up` 作为普通命令，只启动必要受限服务；
- 后端或约束无法落实时拒绝，不回退宿主机。

当前 Compose 实现分为受限计划和受限单服务启动：

- 只读取工作区内的普通 Compose 文件，继续遵守大小、符号链接和硬链接边界；
- 服务数量、服务名称、依赖引用和循环依赖在解析阶段校验；
- 拒绝 `build`、未固定 digest 镜像、动态镜像、`privileged`、额外 Capabilities、设备、端口、宿主机/普通卷、`env_file`、Compose secrets/configs、host 命名空间和危险 `security_opt`；
- 环境变量只输出键名，不输出值；
- `policy_compatible=true` 只表示计划通过静态策略检查，不代表已经启动，也不替代后续逐服务授权和执行检查；
- `start_project_service` 只能启动显式指定且通过静态策略的服务及其传递 `depends_on`，仍不执行 `docker compose up`；
- 服务使用任务级 `Internal=true` Docker 网络，应用沙箱和该任务服务加入同一网络，服务名作为网络别名；
- 服务镜像继续经过本地存在/允许 Registry/固定 digest 校验；
- 服务容器固定使用非 root、只读根文件系统、`/tmp` tmpfs、Drop ALL Capabilities、`no-new-privileges`、资源上限和内部网络；
- 不允许端口发布、卷挂载、Docker Socket、特权配置、附加 Capabilities 或设备；
- Environment 只接受 Compose 中的显式标量字面量，禁止空值宿主继承和 `$` 动态插值；
- 服务启动工具属于高风险 `EXECUTE` 操作，必须逐次审批、执行前审计并绑定 Execution；
- 同一任务复用同一服务配置；配置变化时拒绝复用并要求结束任务；
- 任务结束、失败、取消或淘汰时，先删除服务容器和应用沙箱，再删除任务网络；
- 依赖支持 `service_started`、`service_healthy` 和 `service_completed_successfully`；`service_healthy` 要求被依赖服务显式声明 Compose healthcheck；
- `service_completed_successfully` 等待容器退出并仅接受 exit code 0；非 0 或超时均失败；
- 依赖的 `required=false`、`restart=true` 会在计划阶段拒绝；
- 服务级 `restart` 仅允许 `no/false` 或有界 `on-failure:N`（`N=1..5`）；`always`、`unless-stopped` 和无上限 `on-failure` 拒绝；
- 有界重启由 Docker 容器策略落实，任务清理仍通过删除容器保证不会跨任务残留；
- healthcheck 的 `CMD`/`CMD-SHELL` 命令、`interval`、`timeout`、`retries`、`start_period` 静态校验后转为 Docker 健康检查参数；
- 被 `service_healthy` 依赖的服务启动后轮询 Docker health status，状态 `unhealthy`、缺失 healthcheck 或超时均失败并回滚本次新启动服务；
- 健康等待时间不得超过任务剩余预算；
- 启动序列中后续服务失败时，停止本次新启动的服务；任务结束时统一清理全部服务；
- 当前不实现无限失败重启、常驻重启和持久卷。

### 3.6 受控代理容器

受控代理支持两种模式：

- 管理员预配置外部代理，Agent 只校验 internal 网络并注入 `proxy_url`；
- `managed_proxy.enabled=true` 时由 Agent 管理容器和网络生命周期。

Managed Proxy 支持两种实现：

- `implementation: command`：管理员提供可信代理镜像和 argv command；Agent 只提供白名单/端口环境变量并验证容器网络契约；
- `implementation: builtin`：Agent 使用固定 Python 命令并只读挂载包内 `proxy_server.py`，管理器不执行外部代理命令。

内置代理边界：

- 只接受 `CONNECT host:443`，拒绝明文 HTTP 和其他端口；
- 仅允许 `allowed_domains` 中的精确域名及其子域，拒绝 IP 字面量和后缀拼接伪域名；
- DNS 解析后只接受全局公网地址，拒绝私有、回环、链路本地、组播、保留和未指定地址；
- 连接解析并校验后的 IP，而不是再次按域名连接，避免 DNS 重绑定；
- 不解析 TLS 内容，不读取或记录代理载荷；
- 使用容器 healthcheck 验证代理端口已开始监听；
- Python 镜像本身仍需固定 digest 并由管理员确认可信；Agent 不验证镜像中 Python 运行时是否被篡改。

Managed Proxy 规则：

- 代理镜像必须固定到 digest，并经过本地存在/允许 Registry 校验；
- 启动命令来自可信管理员配置，模型不能修改；
- 自动确保受控 internal 网络和专用 external bridge 网络存在，两者不能相同；
- 代理容器只连接 internal 与 external 两个网络，镜像本身不需要也不得发布宿主端口；
- 代理容器固定使用非 root、只读根文件系统、`/tmp` tmpfs、Drop ALL Capabilities、`no-new-privileges` 和资源上限；
- 应用沙箱仍只能连接 internal 网络，通过代理别名使用 HTTP/HTTPS 代理；
- 代理 URL 的 host 和 port 必须与受管容器的网络别名、监听端口一致；
- 注入 `AGENT_PROXY_ALLOWED_DOMAINS` 和 `AGENT_PROXY_LISTEN_PORT`；外部 command 代理必须自行落实域名、端口和私有地址拦截；
- 内置代理由 Agent 落实上述策略；外部 command 代理仍须由管理员审计，Agent 不证明其内部过滤逻辑；
- Agent 正常关闭时删除代理容器和专用 external 网络；崩溃残留由实例标签清理；internal 网络可能被用户共享，不自动删除。

### 3.7 Docker 隔离下限

- 默认无网络；联网需授权和受控代理；配置域名列表不等于落实网络白名单；
- 非 root UID/GID；
- 根文件系统只读；工作区按授权挂载；限制 tmpfs；
- Drop ALL Capabilities，启用 no-new-privileges，使用 seccomp/AppArmor，禁止 privileged；
- 不挂载根目录、Home、Docker Socket；禁用 host network/PID/IPC 和宿主设备；
- 限制 CPU、内存、进程、时间、输出和磁盘；
- 环境变量不继承宿主，只使用显式非敏感白名单；
- 模型 API Key、数据库/云/SSH/Git/Docker/Keychain 凭据默认不进入沙箱；
- 不挂载凭据目录和认证代理 Socket；不通过 build arg、镜像层或 Compose 泄漏；
- 需访问外部服务时，按任务授权，优先受控代理或短期最小权限令牌；
- Docker daemon 接近宿主 root，只能由受信宿主侧 Backend 使用；
- 高风险或多租户代码评估 gVisor、MicroVM 或远程沙箱。

## 4. 输出与日志保护

### 4.1 三层数据

| 层 | 保存原则 |
| --- | --- |
| 原始输出 | 仅在必要时受控临时保存，严格权限、短 TTL、默认不长期保存 |
| 持久化日志 | 默认先脱敏再保存；原始保留需明确策略、授权、加密和过期清理 |
| 模型可见输出 | 必须经过 Output Guard 的大小限制、脱敏、截断或摘要 |

### 4.2 组件边界

| 组件 | 职责 | 不负责 |
| --- | --- | --- |
| Output Collector | 流式字节/内存/磁盘上限 | Token 和上下文 |
| Output Guard | 脱敏、截断、摘要、持久化和模型可见性 | 原始无限缓冲 |
| Context Manager | Token 预算和上下文选择 | 进程输出收集 |

### 4.3 流式处理顺序

1. Collector 对原始字节执行硬上限；
2. 内容在进入日志或模型前进行有状态脱敏；
3. 每类规则定义最大匹配窗口或开始/结束标记；不使用固定 256 字节作为所有秘密的保证；
4. PEM 私钥、证书链等使用状态机；
5. 流结束时处理剩余缓冲；
6. 脱敏完成后再做可见/持久化截断或摘要。

硬上限超过时按策略停止收集或终止命令。无法确认进程已停止或副作用时，按执行状态机进入 `FAILED`、`CANCELLED` 或 `UNKNOWN`。

沙箱不得挂载 Agent 日志、数据库、配置或整个 `data/`；审计只保存摘要和元数据。

## 5. 异常与失败关闭

- 策略无法读取或解析：敏感操作拒绝；
- 资源无法可靠规范化：拒绝；
- 审批过期或不匹配：拒绝；
- 必需审计失败：拒绝副作用；
- Docker 不可用、镜像失败、约束无法落实：拒绝，不回退宿主机；
- 取消/超时无法确认外部停止：`UNKNOWN`；
- 输出过大：按上限截断或终止；
- 任何不确定的安全结果：失败关闭。

## 6. 测试要求

- 默认拒绝、多资源和资源边界；
- 路径穿越、符号链接、硬链接、TOCTOU；
- 授权上限/能力需求编译矩阵；
- 审批一对一、指纹稳定性、过期、复用和原子消费；
- 执行前审计失败关闭；
- 工作区模式真实边界和过滤副本；
- 沙箱复用不导致授权复用；
- 生命周期、取消、超时和孤儿清理；
- 镜像 digest、构建隔离和 Compose 限制；
- 环境变量和凭据隔离；
- 输出分层、流式脱敏边界和截断；
- 后端不可用时失败关闭。
