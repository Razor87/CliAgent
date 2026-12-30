"""安全授权、审批和审计使用的事件与决策模型。

这些对象是 Security Manager、Tool Executor 和 Storage 之间的契约。
授权请求必须绑定具体 execution_id、动作、规范资源、主体和策略版本；
审批结果只表示允许该次操作，不等于已经执行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Mapping

from agent.domain.execution import AuthorizationCeiling


class ActionType(str, Enum):
    """安全策略可以判断的动作类型。"""

    READ = "read"
    LIST = "list"
    WRITE = "write"
    DELETE = "delete"
    EXECUTE = "execute"


class DecisionEffect(str, Enum):
    """Security Manager 对一次授权请求的结论。"""

    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


class ApprovalStatus(str, Enum):
    """审批记录的不可逆生命周期状态。"""

    PENDING = "pending"
    APPROVED = "approved"
    CONSUMED = "consumed"
    REJECTED = "rejected"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class Subject:
    """发起操作的主体；默认是本地 Agent 进程。"""

    subject_id: str
    subject_type: str = "agent"


@dataclass(frozen=True, slots=True)
class Resource:
    """经过路径规范化和工作区校验的资源标识。"""

    resource_type: str
    canonical_path: str
    workspace_root: str
    relative_parts: tuple[str, ...]
    content_hash: str | None = None


@dataclass(frozen=True, slots=True)
class ResourceSet:
    """一次操作涉及的资源集合。"""

    resources: tuple[Resource, ...] = ()


@dataclass(frozen=True, slots=True)
class AuthorizationRequest:
    """送入 Security Manager 的完整授权请求。"""

    subject: Subject
    execution_id: str
    tool_name: str
    action: ActionType
    resources: ResourceSet
    arguments: Mapping[str, Any] = field(default_factory=dict)
    task_id: str | None = None
    conversation_id: str | None = None
    policy_version: str = "local"
    requires_approval: bool = False


@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    """授权结果和可执行的不可放宽约束上限。"""

    effect: DecisionEffect
    reason: str
    ceiling: AuthorizationCeiling | None = None
    approval_id: str | None = None
    approval: ApprovalRequest | None = None


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """绑定单个 execution_id 的一次性审批请求。"""

    approval_id: str
    execution_id: str
    approval_fingerprint: str
    status: ApprovalStatus
    tool_name: str = ""
    action: str = ""
    resource_paths: tuple[str, ...] = ()
    argument_summary: str = ""
    approved_by: str | None = None
    approved_at: datetime | None = None
    expires_at: datetime | None = None
    consumed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """可持久化的安全审计事件；details 不得包含密钥或正文内容。"""

    event_type: str
    execution_id: str | None
    tool_name: str
    policy_version: str | None = None
    trace_id: str | None = None
    span_id: str | None = None
    decision: str | None = None
    reason: str | None = None
    resource_paths: tuple[str, ...] = ()
    status: str | None = None
    timestamp: datetime | None = None
    details: Mapping[str, Any] = field(default_factory=dict)
