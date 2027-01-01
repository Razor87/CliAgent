# Agent 详细设计文档索引

> 状态：详细设计索引 `v1.1.0`
> 日期：`2027-01-01`
> 上级基线：[ARCHITECT.md](../../ARCHITECT.md)

## 文档层级

1. [ARCHITECT.md](../../ARCHITECT.md)：稳定的系统架构、模块边界、依赖方向、架构红线和阶段门禁。
2. `doc/design/`：按模块或跨模块契约组织的详细设计，可在不改变架构边界的前提下迭代。
3. `doc/adr/`：后续用于记录重要且不易逆的决策。当前尚未建立 ADR 目录。

详细设计不得与 `ARCHITECT.md` 冲突。发生冲突时，以 `ARCHITECT.md` 的模块边界和安全红线为准，并应同步修正详细设计。

## 模块与详细设计映射

| 模块或主题 | 详细设计 |
| --- | --- |
| 配置、运行目录与包内资源 | [configuration-and-resources.md](configuration-and-resources.md) |
| 共享运行时与 CLI/TUI/GUI 前端边界 | [runtime-and-frontends.md](runtime-and-frontends.md) |
| 模型协议、终止原因、推理历史 | [model-protocol-adaptation.md](model-protocol-adaptation.md) |
| 上下文、Token 预算与裁剪 | [context-management.md](context-management.md) |
| 工具契约、执行流程与超时 | [tools-and-execution.md](tools-and-execution.md) |
| 安全授权、审批、沙箱与输出保护 | [security-and-sandbox.md](security-and-sandbox.md) |
| 持久化、执行状态机与崩溃恢复 | [storage-and-reliability.md](storage-and-reliability.md) |
| Skill 发现、校验、快照与调用 | [skills.md](skills.md) |
| 结构化日志与可观测性 | [observability.md](observability.md) |

## 维护原则

- 项目目录结构和模块职责变化时，先更新 `ARCHITECT.md`，再同步对应详细设计。
- 同一规则只定义一个权威位置，其他文档只保留摘要和链接。
- 供应商专有差异进入 Provider Profile 或 Adapter 设计，不在架构文档中建立供应商专章。
- 临时实现方案和具体任务计划不写入本目录。
