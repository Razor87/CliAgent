# 贡献指南

## Commit 规范

本项目采用 [Conventional Commits](https://www.conventionalcommits.org/) 规范。

### 格式

```
<type>(<scope>): <subject>
```

- `type`：提交类型，必填
- `scope`：影响范围，可选，建议填写
- `subject`：简短描述，必填

### Type 类型

| type | 含义 | 使用场景 |
|---|---|---|
| `feat` | 新功能 | 新增工作区、会话、工具等 |
| `fix` | 修复 bug | 修复权限判断错误、工具调用失败等 |
| `refactor` | 重构 | 不改变行为的代码结构调整 |
| `perf` | 性能优化 | 减少启动耗时、优化上下文裁剪 |
| `docs` | 文档 | README、系统设计、注释 |
| `style` | 格式 | 不影响逻辑的代码格式调整 |
| `test` | 测试 | 新增或修改测试 |
| `chore` | 杂项 | 依赖更新、构建配置、`.gitignore` 调整 |
| `build` | 构建系统 | `pyproject.toml`、Tauri 配置、前端构建配置变更 |
| `ci` | CI 配置 | GitHub Actions、Gitee Go 等流水线 |
| `revert` | 回滚 | 撤销之前的提交 |

### Scope 建议

| scope | 对应模块 |
|---|---|
| `runtime` | `src/agent/runtime.py` |
| `bootstrap` | `src/agent/bootstrap.py` |
| `entrypoints` | `src/agent/entrypoints/` |
| `gateway` | `src/agent/gateway/` |
| `core` | `src/agent/core/` |
| `domain` | `src/agent/domain/` |
| `adapters` | `src/agent/adapters/`、`src/agent/factory/` |
| `context` | `src/agent/context/` |
| `skills` | `src/agent/skills/` |
| `tools` | `src/agent/tools/` |
| `security` | `src/agent/security/` |
| `sandbox` | `src/agent/sandbox/` |
| `storage` | `src/agent/storage/` |
| `config` | `src/agent/config/`、`config/` |
| `utils` | `src/agent/utils/` |
| `tui` | `ui-tui/` |
| `gui` | `ui-gui/` |
| `deps` | 依赖变更 |
| `ci` | GitHub Actions 和流水线配置 |
| `docs` | README、架构和详细设计文档 |

scope 不是必填，但填了之后 `git log` 更清晰。多个 scope 可用逗号分隔，如 `feat(gateway,tools): ...`。

### Subject 规则

- 用**祈使句**，如“添加”而不是“添加了”
- 不超过 50 个字符（中文约 25 字）
- 结尾不加句号
- 描述“做了什么”，不描述“怎么做的”

### 示例

```
feat(gateway): 添加本地 JSON-RPC Gateway
feat(runtime): 添加 AgentRuntime 共享入口
fix(security): 修复审批指纹绑定错误
refactor(runtime): 统一前端运行时入口
docs: 添加系统设计文档
chore(deps): 升级 setproctitle 到 1.3.8
build(gui): 配置 Tauri 窗口最小尺寸
style(tui): 统一 Node 组件缩进
test(gateway): 补充取消请求测试
```

### 提交前检查清单

1. `type` 是否准确（新功能用 `feat`，不是 `chore`）
2. `scope` 是否对应实际改动的模块
3. `subject` 是否简洁、祈使句、无句号
4. 一次提交是否只做一件事（不要把“加功能 + 改格式 + 更新文档”混在一个 commit）
5. 是否误提交了 `node_modules/`、`target/`、`.venv/`、`dist/`、`.env` 等
