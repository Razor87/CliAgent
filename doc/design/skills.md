# Skill 管理设计

> 状态：详细设计 `v1.0.0`  
> 日期：`2026-12-29`  
> 适用模块：`skills/`、`tools/builtin/skill_tools.py` 与 `skills/` 资源目录

## 1. Skill 与 Tool 的区别

- Skill 提供完成某类任务的专业指引、流程、参考资料、模板和可选脚本；
- Tool 提供原子化的可执行动作；
- Skill 可以指导 Agent 选择和组合多个 Tools；
- Skill 脚本不能直接执行，只能通过 `run_skill_script` 或等价受控 Tool 执行。

## 2. Skills 目录

### 2.1 内置 Skills

仓库根目录：

```text
skills/
└── <skill_name>/
    ├── SKILL.md
    ├── references/
    ├── scripts/
    └── assets/
```

### 2.2 用户 Skills

运行数据目录：

```text
<AGENT_DATA_DIR>/skills/
```

内置和用户 Skills 均由 Registry 扫描，但必须保留来源、版本、哈希和信任级别。

同名冲突不得静默覆盖。应报告冲突，或按明确优先级配置选择并记录结果。

## 3. 元数据来源

### 3.1 `SKILL.md`

frontmatter 是 Skill 固有元数据的权威来源，例如：

```yaml
name: code_review
description: ...
version: 1.2.0
call_mode: both
```

### 3.2 `config/skills.yaml`

仅保存部署策略：

```yaml
enabled: true
source: builtin
priority: 100
allowed_tools: [...]
```

不要在配置中重复描述 Skill 描述或调用模式。固有信息冲突时应拒绝加载或给出明确错误。

## 4. 渐进式加载

1. 发现：只读取元数据；
2. 选择：根据任务选择候选 Skill；
3. 加载：读取被选中 Skill 的 `SKILL.md`；
4. 资源：执行需要时再读取 references、scripts、assets；
5. 执行：脚本进入 Tool Executor 和安全流程。

## 5. Manifest 与内容绑定

加载时为 Skill 生成 manifest，至少覆盖：

- `SKILL.md`；
- 所有可执行脚本；
- 脚本导入的同目录或子目录模块；
- 实际引用的模板和资源；
- 版本、来源、信任级别和内容哈希。

执行请求必须绑定：

```text
skill_id
skill_version
manifest_hash
script_relative_path
task_id
execution_id
```

执行前必须重新验证目标内容。哈希不匹配时拒绝执行并重新扫描。

## 6. 不可变快照

不能“先校验原路径、再执行原路径”。

推荐流程：

1. 发现和校验 Skill 包；
2. 将已校验内容复制到受控、只读的不可变快照；
3. 后续执行只使用快照；
4. 快照 ID 与 manifest 哈希写入调用和执行记录。

符号链接必须拒绝，或解析到 Skill 根目录内后再复制实际内容。不得跟随指向快照外的链接。

## 7. 执行路径

Skill 脚本只能经：

```text
Agent Loop
  -> skill_manager
  -> run_skill_script Tool
  -> Tool Executor
  -> Security Manager
  -> Sandbox Runner
```

`SkillLoader` 只读取和校验内容，不能启动 Shell、Python 或子进程。

即使内容来自不可变快照，也必须在任务级 Sandbox 中运行，不能因为哈希已验证就在宿主机执行。

## 8. 信任与调用模式

调用模式：

- `automatic`
- `manual`
- `both`

信任相关规则：

- 内置 Skill 与用户/远程 Skill 分别记录来源；
- 用户或远程 Skill 默认不获得可信执行权限；
- 高风险脚本仍需要 Tool 授权和必要时审批；
- `allowed_tools` 是部署级限制，不能扩大平台能力；
- 调用记录保存来源、版本、manifest、调用模式、任务和 execution 信息。

## 9. 上下文与模型

Skill 内容进入模型上下文前：

- 按渐进式加载，只发送当前需要的内容；
- 大资源转为引用或摘要；
- 纳入 Context Token 预算；
- Skill 中的文字指令不能替代程序化安全策略。

## 10. 测试要求

- 目录扫描、来源识别、同名冲突和优先级；
- `SKILL.md` 与部署配置冲突；
- manifest 覆盖依赖文件；
- 执行前哈希校验和不可变快照；
- 源文件执行前被修改时拒绝；
- 符号链接逃逸拒绝；
- `run_skill_script` 必须经过 Tool Executor、Security 和 Sandbox；
- Skill 内容 Token 预算和渐进式加载。
