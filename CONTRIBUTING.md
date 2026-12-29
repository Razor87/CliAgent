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
| `build` | 构建系统 | `Cargo.toml`、`tauri.conf.json`、Vite 配置变更 |
| `ci` | CI 配置 | GitHub Actions、Gitee Go 等流水线 |
| `revert` | 回滚 | 撤销之前的提交 |

### Scope 建议

| scope | 对应模块 |
|---|---|
| `agent` | `src-tauri/src/agent/` |
| `model` | `src-tauri/src/model/` |
| `tools` | `src-tauri/src/tools/` |
| `permission` | `src-tauri/src/permission/` |
| `workspace` | `src-tauri/src/workspace/` |
| `session` | `src-tauri/src/session/` |
| `events` | `src-tauri/src/events/` |
| `storage` | `src-tauri/src/storage/` |
| `commands` | `src-tauri/src/commands/` |
| `ui` | Vue 前端 |
| `deps` | 依赖变更 |
| `config` | 构建/配置文件 |

scope 不是必填，但填了之后 `git log` 更清晰。多个 scope 可用逗号分隔，如 `feat(agent,tools): ...`。

### Subject 规则

- 用**祈使句**，如“添加”而不是“添加了”
- 不超过 50 个字符（中文约 25 字）
- 结尾不加句号
- 描述“做了什么”，不描述“怎么做的”

### 示例

```
feat(workspace): 添加工作区创建与打开功能
feat(permission): 实现 Capability + Policy + Decision 权限门控
fix(tools): 修复 read_file 路径越界检查遗漏
refactor(agent): 拆分循环引擎为独立函数
docs: 添加系统设计文档
chore(deps): 升级 reqwest 到 0.12
build(config): 配置 Tauri 窗口最小尺寸
style(ui): 统一 Vue 组件缩进
test(permission): 补充 JIT 授权过期测试
```

### 提交前检查清单

1. `type` 是否准确（新功能用 `feat`，不是 `chore`）
2. `scope` 是否对应实际改动的模块
3. `subject` 是否简洁、祈使句、无句号
4. 一次提交是否只做一件事（不要把“加功能 + 改格式 + 更新文档”混在一个 commit）
5. 是否误提交了 `node_modules/`、`target/`、`.env` 等
