# 配置、运行目录与包内资源设计

> 状态：详细设计 `v1.0.7`  
> 日期：`2026-12-29`  
> 适用模块：`config/`、`domain/model_config.py`、`bootstrap.py`、`resources/` 和运行数据目录

## 1. 目标与边界

本项目包含四种不同的配置或资源来源，不能混为一谈：

| 类型 | 位置 | 是否提交 | 职责 |
| --- | --- | --- | --- |
| 静态配置数据 | 根目录 `config/*.yaml` | 是 | 模型、运行、安全、沙箱和 Skill 部署策略 |
| 配置值对象与 Schema | `domain/model_config.py` | 是 | 定义类型化配置对象，不读取文件 |
| 配置加载逻辑 | `config/config_loader.py` | 是 | 读取 YAML、环境覆盖、路径解析和启动校验 |
| 运行数据 | 默认 `data/`，可通过 `AGENT_DATA_DIR` 修改 | 否 | 数据库、上传、输出、临时工作区和用户 Skills |
| 随程序分发资源 | `src/agent/resources/` | 是 | Tokenizer 等代码运行所需的静态资源 |

`domain/model_config.py` 只定义配置值对象和 Schema。`config/config_loader.py` 负责生成这些对象；业务模块不得重复解析 YAML。

## 2. 根目录配置

| 路径 | 职责 |
| --- | --- |
| `config/models.yaml` | 模型、API 地址、密钥环境变量名、配置能力、验证状态、Provider Profile 和 Tokenizer 引用 |
| `config/security.yaml` | 工具授权、资源范围、审批及过期时间、输出保护和审计策略 |
| `config/sandbox.yaml` | 沙箱后端、镜像、工作区模式、网络、环境变量白名单、资源和生命周期 |
| `config/skills.yaml` | Skill 来源、启用、优先级和部署限制 |
| `config/settings.yaml` | 默认模型、循环上限、任务总超时、执行租约、模型调用重试、路径和日志级别 |

配置中只允许保存密钥的环境变量名：

```yaml
api_key_env: DEEPSEEK_API_KEY
```

不得在 YAML、日志、数据库或包内资源中保存真实 API Key。

## 3. 配置加载契约

配置加载需要：

- 在启动时校验必填字段、类型、枚举取值和模块间引用关系；
- 解析相对路径时使用配置约定的根目录，不依赖进程当前工作目录；
- 允许通过环境变量覆盖数据目录、日志级别等运行参数，但不允许任意覆盖安全红线和密钥内容；
- 对安全、沙箱配置生成稳定的 `policy_version` 内容哈希；
- 对密钥字段只保留环境变量名称，由真正需要访问该服务的组件按需解析；
- 模型调用重试必须校验次数、延迟上限和 `retry_transport` 布尔值，不能在安全或协议错误上自动重试；
- `execution_lease_seconds` 必须是受控正整数；每个数据目录通过 `agent.lock` 强制单实例写入，启动恢复前必须成功取得该锁；
- `task_timeout_seconds` 必须是受控正整数；它定义单个任务的单调时钟总预算，不能由模型工具参数覆盖；
- `security.approval.expire_after_seconds` 必须是受控正整数，审批请求创建时写入过期时间，不能由模型参数覆盖；
- `sandbox.network.managed_proxy` 启用时必须同时启用 sandbox/network、提供固定 digest 镜像、非空 allowed_domains，并保证 proxy URL host/port 与容器名和监听端口一致；
- `implementation=command` 时必须提供可信 argv command；`implementation=builtin` 时必须省略 command，并由 Agent 使用固定 Python 启动命令和包内只读代理脚本；
- `log_level` 必须匹配 Python 标准日志级别；日志采用结构化 JSON，并遵循 [observability.md](observability.md) 的字段与脱敏规则；
- 在以下情况失败关闭：
  - 启用了命令执行但不存在可用沙箱；
  - 授权根目录为空却要求工作区访问；
  - 必需的安全或沙箱约束无法被配置的后端支持；
  - Provider Profile 版本、字段或能力声明非法。

## 4. 运行数据目录

默认运行根目录为 `data/`，可通过 `AGENT_DATA_DIR` 指向安装目录之外的位置：

```text
data/
├── agent.db
├── uploads/
├── outputs/
├── sandboxes/
└── skills/
```

| 路径 | 用途 | 生命周期 |
| --- | --- | --- |
| `agent.db` | 会话、消息、执行、审批、审计等 | 长期保存 |
| `uploads/` | 用户上传文件 | 按数据策略清理 |
| `outputs/` | Agent 生成的受控产物 | 按数据策略清理 |
| `sandboxes/` | 任务临时副本和构建输出 | 任务结束和启动恢复时清理 |
| `skills/` | 用户安装或修改的 Skills | 用户管理，启动时扫描 |

数据库、上传和输出可能包含用户数据，默认不提交 Git，并应限制访问权限、设置备份和清理策略。临时沙箱副本不得被当作持久化存储。

## 5. 包内资源目录

代码运行必需的静态资源统一放在：

```text
src/agent/resources/
└── <resource_domain>/
    └── <resource_id>/
        ├── ...
        ├── manifest.json       # 资源标识、版本、校验和
        └── LICENSE             # 如上游分发要求
```

资源约定：

- 使用 `importlib.resources` 或等价机制加载，不能依赖当前工作目录。
- `pyproject.toml` 必须配置 package data，保证构建后的包包含资源文件。
- 每个资源绑定稳定 ID 和版本；资源内容变化时更新校验和。
- 只保留运行时实际需要的文件，不放入下载压缩包、示例脚本、临时文件或模型权重。
- 上游许可证要求随分发保留时，将许可证放在对应资源目录。
- 资源缺失、版本不匹配或校验和错误时，应明确失败，不能静默使用错误版本。

## 6. Tokenizer 资源约定

Tokenizer 是“包内资源”的一种，不作为供应商独立配置章节：

```text
src/agent/resources/tokenizers/
└── <tokenizer_id>/
    ├── tokenizer.json
    ├── tokenizer_config.json
    └── LICENSE               # 如上游要求
```

- `config/models.yaml` 通过 `tokenizer: <tokenizer_id>` 引用资源；只有本地开发、测试或高级覆盖场景才允许配置外部资源路径。
- 本地文件下载目录不直接作为运行时路径。将必要资源复制到包内资源目录或受控缓存目录，并保留版本与校验和。
- 官方示例脚本、ZIP 文件和不参与加载的文件不进入资源目录。
- 多个模型只有在明确确认词表和模板版本完全一致时，才可共享同一个 Tokenizer Profile；不能仅因供应商兼容 OpenAI 协议就共享。
- Tokenizer 的具体预算、估算和校准规则由 [context-management.md](context-management.md) 定义；模型协议映射由 [model-protocol-adaptation.md](model-protocol-adaptation.md) 定义。

## 7. 启动与组合根

`bootstrap.py` 负责：

1. 加载并校验配置；
2. 解析数据目录和包内资源；
3. 创建 Repository、Adapter、Registry、Security、Sandbox 和 Context；
4. 检查可选能力与后端可用性；
5. 失败时输出明确错误并停止启动。

业务模块不得通过全局变量、隐式单例或自行读取 YAML 绕过组合根。

## 8. 测试要求

- YAML 必填项、类型、引用和非法组合校验；
- 环境变量覆盖与秘密引用；
- 当前目录变化时路径解析仍正确；
- 包资源定位、版本和校验和；
- 资源缺失或校验失败时失败关闭；
- 运行数据和包内资源目录不发生混用。
