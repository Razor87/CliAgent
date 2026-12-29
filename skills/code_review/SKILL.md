---
name: code_review
description: Review local code for correctness, security, maintainability, and missing tests.
version: 1.0.0
call_mode: both
keywords:
  - review
  - code review
  - 代码审查
  - 评审
---

# Code Review

当用户要求审查代码时：

1. 先确认审查范围和工作区边界。
2. 使用 `read_file`、`list_directory` 等受控工具读取相关文件。
3. 优先识别正确性、安全边界、错误处理和回归风险。
4. 区分“确定的问题”和“可以进一步确认的风险”。
5. 每条问题提供具体文件、原因和修改建议。
6. 不执行写入或删除操作，除非用户明确要求修复。
