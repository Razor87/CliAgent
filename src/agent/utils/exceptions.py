class AgentError(Exception):
    """Base exception for project-level failures."""


class ConfigurationError(AgentError):
    """Configuration is missing, malformed, or internally inconsistent."""


class UnsupportedCapabilityError(AgentError):
    """Requested model capability is not supported by configuration or adapter."""


class ToolValidationError(AgentError):
    """Tool arguments do not satisfy the declared schema."""


class ToolExecutionError(AgentError):
    """A validated and authorized tool failed during execution."""


class TaskTimeoutError(AgentError):
    """The overall task deadline was exceeded."""


class TaskCancelledError(AgentError):
    """A local cancellation token stopped the current task."""


class StorageError(AgentError):
    """A durable storage or single-instance invariant failed."""


class SandboxError(AgentError):
    """Base exception for sandbox lifecycle and execution failures."""


class SandboxUnavailableError(SandboxError):
    """Configured sandbox backend or image is unavailable."""


class SandboxPolicyError(SandboxError):
    """Capability demand exceeds authorization or sandbox constraints."""


class SkillError(AgentError):
    """Base exception for Skill discovery, loading and execution."""


class SkillValidationError(SkillError):
    """A Skill package is malformed or violates trust rules."""


class SkillConflictError(SkillError):
    """Two Skill sources define the same Skill ID."""


class SkillSelectionError(SkillError):
    """A requested or selected Skill is unavailable."""
