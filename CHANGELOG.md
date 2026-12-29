# Changelog

## 0.1.0 - 2026-12-29

状态：**Frozen**

### 已包含

- OpenAI 兼容多模型接入、终止原因归一化、推理历史、流式响应和有限重试；
- Agent Loop、上下文预算、原子消息组裁剪和确定性摘要；
- 受控本地文件工具、文件搜索、Skills、审批、审计和执行状态机；
- SQLite 会话、消息、执行、审批、审计和崩溃恢复；
- Docker Sandbox、隔离副本、受控项目镜像构建、internal 网络和资源池；
- Compose 受限计划、依赖启动、健康检查、一次性依赖和有界重启；
- 受控代理容器生命周期和内置 HTTPS CONNECT 代理；
- CLI 单次请求、多轮 REPL、结构化调试日志和测试分层。

### 本版本冻结的边界

- 不实现项目 Dockerfile/Compose/Pod/Kubernetes 配置的 LLM 运行环境发现；
- 不实现语言无关的临时程序统一执行工具；
- 不实现 Compose 常驻/无限重启；
- 不实现多实例分布式调度；
- 文件事务采用预检、备份、journal、补偿回滚和启动恢复，不宣称跨文件系统原子提交。

### 验证

- 单元测试：`152 passed`；
- 全量测试：`154 passed, 7 skipped`；
- 真实 Docker 集成测试：`5 passed, 1 skipped`；
- 真实供应商 live smoke test 默认跳过，需要凭据和模型配置。

