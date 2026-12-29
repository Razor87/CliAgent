# 测试指南

## 1. 默认测试

只运行单元测试（不依赖 Docker 和真实供应商凭据）：

```bash
uv run pytest -q -m 'not docker and not live and not sse'
```

运行全量默认测试：

```bash
uv run pytest
```

默认测试不访问外部模型供应商，包含：

- Domain、配置、上下文、Token 估算；
- 模型 Adapter 单元测试；
- Agent Loop、工具、安全、审批、Skills；
- SQLite、恢复、Compose 规划和代理策略；
- 单元测试中的 Sandbox Fake Backend。

默认测试中的真实 Docker/live 用例会跳过。

## 2. 本地 HTTP SSE 集成测试

测试使用本地回环 HTTP SSE 服务，不访问外部供应商，但需要本机允许绑定回环端口：

```bash
uv run pytest -m sse
```

## 3. 真实供应商 smoke test

需要明确指定模型配置和真实凭据：

```bash
AGENT_TEST_LIVE_MODEL=deepseek_flash uv run pytest -m live
```

未设置 `AGENT_TEST_LIVE_MODEL` 时测试跳过。

## 4. 真实 Docker 测试

需要 Docker Engine 和本地固定 digest 镜像：

```bash
AGENT_TEST_DOCKER_IMAGE='alpine:3.22@sha256:<digest>' \
  uv run pytest -m docker
```

覆盖：

- 断网命令执行和容器隔离；
- 受控 Dockerfile 构建；
- internal 网络；
- Compose 任务服务、健康检查和一次性依赖；
- managed proxy 容器双网络生命周期。

如果提供包含 Python 的固定 digest 镜像，还可以执行内置代理容器启动测试：

```bash
AGENT_TEST_DOCKER_IMAGE='alpine:3.22@sha256:<digest>' \
AGENT_TEST_BUILTIN_PROXY_IMAGE='python:3.12-slim@sha256:<digest>' \
  uv run pytest -m docker
```

## 5. 常用组合

```bash
uv run pytest -q
uv run pytest tests/test_agent.py
uv run pytest -q -m 'not docker and not live and not sse'
```

