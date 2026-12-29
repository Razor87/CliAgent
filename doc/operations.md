# 运行与配置操作指南

本文档集中说明个人 Agent 的详细配置和高级操作。基础启动与会话用法见 [README](../README.md)。

## 1. 默认安全边界

以下能力默认关闭：

| 能力 | 默认值 |
| --- | --- |
| 本地文件写入 | `security.workspace.allow_write: false` |
| 本地文件删除 | `security.workspace.allow_delete: false` |
| Sandbox 命令执行 | `security.command_execution.enabled: false` |
| `workspace_write` | `security.command_execution.allow_workspace_write: false` |
| 受控网络 | `security.command_execution.allow_network: false` |
| Docker Sandbox | `sandbox.enabled: false` |
| 项目镜像构建 | `sandbox.build.enabled: false` |
| 用户 Skill 脚本 | `skills.trust_user_scripts: false` |

所有高风险操作都需要经过授权和审批。审批带 TTL，并与具体 Execution、参数、资源和文件内容哈希绑定。

## 2. 本地文件写入与删除

`write_file` 和 `delete_file` 直接修改宿主工作区，默认关闭。需要时在 `config/security.yaml` 中显式设置：

```yaml
security:
  workspace:
    allow_write: true
    allow_delete: true
    delete_requires_approval: true
```

约束：

- 写入采用同目录临时文件、`fsync` 和原子替换；
- 删除只允许普通文件，默认要求交互审批；
- 路径使用目录文件描述符和 `O_NOFOLLOW`；
- 符号链接、硬链接、目录逃逸和审批后被替换的目标会被拒绝；
- 写入、删除和 Compose 文件审批会绑定内容哈希。

## 3. 启用受限命令执行

`run_command` 默认关闭。启用前需要：

1. 在 `config/sandbox.yaml` 中设置 `sandbox.enabled: true`；
2. 配置一个本地已存在且固定到 digest 的镜像；
3. 在 `config/security.yaml` 中设置 `command_execution.enabled: true`；
4. 确保 Docker Engine 可用。

示例镜像：

```yaml
sandbox:
  enabled: true
  image: python:3.12-slim@sha256:<digest>
```

也可以按项目类型配置镜像：

```yaml
sandbox:
  image_profiles:
    python: python:3.12-slim@sha256:<digest>
    node: node:22-slim@sha256:<digest>
```

默认 `allow_pull: false`，只使用本地镜像。显式开启后，也只允许从 `allowed_registries` 拉取固定 digest 镜像。

命令以 argv 数组传入，不经过 Shell，默认在过滤后的 `isolated_copy` 中运行。每次命令重新授权，同一任务内可以复用容器和副本，任务结束后统一清理。

## 4. 项目镜像构建

项目镜像构建默认关闭，并且是高风险操作。启用前需要：

1. 基础镜像已经存在于本地 Docker；
2. 在 `config/sandbox.yaml` 中设置：

```yaml
sandbox:
  enabled: true
  build:
    enabled: true
    dockerfile: Dockerfile
    builder: default
```

3. 在 `config/security.yaml` 中启用命令策略。

构建流程会：

- 创建过滤后的上下文，排除 `.env`、SSH/云凭据、Git 和符号链接；
- 使用 `--network none` 和 `--pull=false`；
- 拒绝 `# syntax=`、`--security=insecure`、`--allow=`、host 网络和 Docker Socket；
- 要求基础镜像为本地固定镜像；
- 构建后记录本地 image ID；
- 使用审批、执行前审计和 Execution 状态机。

项目 Compose 不会被直接执行；Compose 使用受控服务启动流程。

## 5. 沙箱池与隔离副本

`config/sandbox.yaml` 支持：

```yaml
sandbox:
  lifecycle:
    max_session_seconds: 3600
    idle_timeout_seconds: 1800
    max_active_sessions: 4
```

- 超过最大会话数时，淘汰最久未使用的空闲任务沙箱；
- 正在执行命令的会话不会被淘汰；
- 所有会话都在执行且达到上限时，新任务失败关闭；
- 同一任务内的命令串行执行，不同任务可以并发；
- 淘汰会同时删除容器和隔离副本。

隔离副本中的修改不会自动回写。模型可以：

1. 调用 `preview_isolated_changes` 查看新增、修改、删除、diff 和宿主冲突；
2. 调用 `apply_isolated_changes` 指定要应用的路径。

应用操作属于高风险写入，需要审批。多文件应用会先完成预检，保存旧文件备份和 `data/transactions/` journal；中途失败时逆序回滚，进程崩溃后会在下次启动时恢复。

## 6. 启用 `workspace_write`

默认的 `run_command` 只修改隔离副本。如果确实需要命令直接修改宿主工作区：

```yaml
security:
  command_execution:
    enabled: true
    require_approval: true
    allow_workspace_write: true
```

启用后会额外注册 `run_command_workspace_write`。它仍需要审批、执行前审计和任务沙箱；容器根文件系统保持只读，只有授权工作区可写。

## 7. 受控网络与代理

受控网络有两种模式。

### 7.1 预配置代理

管理员预先创建 Docker internal 网络和代理容器：

```bash
docker network create --internal agent-egress-internal
```

配置：

```yaml
sandbox:
  network:
    enabled: true
    docker_network: agent-egress-internal
    proxy_url: http://agent-proxy:8080

security:
  command_execution:
    enabled: true
    allow_network: true
```

执行前会检查网络真实 `Internal=true`，只把容器接入该网络，并注入 HTTP/HTTPS 代理环境变量。普通 `run_command` 仍使用 `--network none`。

### 7.2 受控代理容器生命周期

Agent 可以管理代理容器的网络、启动和清理：

```yaml
sandbox:
  network:
    enabled: true
    docker_network: agent-egress-internal
    proxy_url: http://agent-proxy:8080
    managed_proxy:
      enabled: true
      implementation: command
      image: your-proxy@sha256:<digest>
      external_network: agent-egress-external
      container_name: agent-proxy
      command: [serve-proxy]
      allowed_domains:
        - pypi.org
        - files.pythonhosted.org
      listen_port: 8080
```

代理容器只连接 internal 和专用 external 网络，不发布宿主端口、不挂载卷，并固定使用非 root、只读根文件系统、Drop ALL Capabilities、`no-new-privileges` 和资源上限。

`implementation: command` 需要管理员提供经过审计的代理镜像和可信命令。Agent 注入：

```text
AGENT_PROXY_ALLOWED_DOMAINS
AGENT_PROXY_LISTEN_PORT
```

代理镜像必须自行落实域名、端口和私有地址限制。

`implementation: builtin` 使用包内只读代理脚本和固定 Python 命令：

```yaml
managed_proxy:
  enabled: true
  implementation: builtin
  image: python:3.12-slim@sha256:<digest>
  external_network: agent-egress-external
  container_name: agent-proxy
  allowed_domains: [pypi.org, files.pythonhosted.org]
  listen_port: 8080
```

内置代理只接受允许域名及其子域的 HTTPS `CONNECT host:443`，拒绝明文 HTTP、其他端口、未知域名和私有/回环/链路本地地址。

正常退出时删除代理容器和专用 external 网络；崩溃残留由下次启动的实例标签清理。

## 8. Compose 受限执行

Compose 不使用 `docker compose up`。

### 8.1 检查服务

`inspect_project_compose` 是只读工具，返回服务、镜像、依赖和策略问题，不返回 Environment 值，也不启动容器。

会拒绝：

- `build`；
- 未固定 digest 镜像；
- `privileged`；
- 额外 Capabilities、设备；
- 端口、宿主机卷、普通卷；
- `env_file`、Compose secrets/configs；
- host 命名空间和危险 `security_opt`；
- `$` 动态 Environment 和宿主环境继承。

### 8.2 启动服务

`start_project_service` 是高风险 `EXECUTE` 工具，需要逐次审批。它按拓扑顺序启动目标及传递依赖，但不会启动无关服务。

支持：

- `service_started`；
- `service_healthy`，被依赖服务必须声明显式 healthcheck；
- `service_completed_successfully`，要求退出码为 0；
- 有界重启 `on-failure:N`，`N=1..5`。

拒绝：

- `service_completed_successfully` 以外的未实现条件；
- `required: false`；
- 依赖项 `restart: true`；
- `always`、`unless-stopped` 和无上限 `on-failure`。

服务使用任务级 internal 网络，应用沙箱和任务服务加入同一网络。任务结束时删除服务容器、应用沙箱和任务网络。

## 9. Skills

- 内置 Skill：`skills/`；
- 用户 Skill：`<AGENT_DATA_DIR>/skills/`；
- Skill 内容生成 manifest 哈希和只读快照；
- 用户 Skill 脚本默认不可执行，需要 `skills.trust_user_scripts: true`；
- 脚本必须通过受控 Tool 执行并重新校验哈希；
- `SKILL.md` 可通过 `interpreter: python3` 指定解释器。

## 10. 当前限制

- 不支持 Compose `always`、`unless-stopped`、无上限失败重启；
- 不支持 Compose 持久卷、端口发布和自动执行 `docker compose up`；
- 内置代理仅支持 HTTPS `CONNECT/443`；
- 文件事务是严格预检、备份、journal、补偿回滚和启动恢复，不等同于跨文件系统事务级原子提交；
- 当前使用单进程 SQLite，不支持多实例部署。

