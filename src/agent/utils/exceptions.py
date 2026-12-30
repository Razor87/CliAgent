"""项目级异常层次。

各模块抛出有语义的异常，由 CLI、AgentLoop 或 ToolExecutor 在边界处转换
成稳定错误码。内部异常不直接代表可继续执行，安全相关失败通常 fail closed。
"""

class AgentError(Exception):
    """项目级异常的公共基类。"""


class ConfigurationError(AgentError):
    """配置缺失、格式非法或组合不自洽。"""


class UnsupportedCapabilityError(AgentError):
    """请求能力未被模型配置或 Adapter 支持。"""


class ToolValidationError(AgentError):
    """工具参数不满足 ToolSpec Schema。"""


class ToolExecutionError(AgentError):
    """已校验并授权的工具在执行阶段失败。"""


class TaskTimeoutError(AgentError):
    """任务总截止时间已耗尽。"""


class TaskCancelledError(AgentError):
    """本地取消令牌停止了当前任务。"""


class StorageError(AgentError):
    """持久化或单实例运行约束被破坏。"""


class SandboxError(AgentError):
    """沙箱生命周期和执行失败的基类。"""


class SandboxUnavailableError(SandboxError):
    """沙箱后端或镜像当前不可用。"""


class SandboxPolicyError(SandboxError):
    """工具能力需求超过授权上限或沙箱约束。"""


class SkillError(AgentError):
    """Skill 发现、加载或执行失败的基类。"""


class SkillValidationError(SkillError):
    """Skill 文件格式非法或违反信任规则。"""


class SkillConflictError(SkillError):
    """两个 Skill 来源定义了相同 ID。"""


class SkillSelectionError(SkillError):
    """请求或匹配的 Skill 当前不可用。"""
