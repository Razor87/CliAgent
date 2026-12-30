"""安全管理模块公开接口。"""

from .audit import AuditSink, InMemoryAuditSink, NullAuditSink
from .manager import SecurityManager
from .output_guard import OutputGuard
from .policy import SecurityPolicy
from .resource_guard import ResourceAccessError, ResourceGuard
from .types import (
    ActionType,
    AuditEvent,
    AuthorizationDecision,
    AuthorizationRequest,
    DecisionEffect,
    Resource,
    ResourceSet,
    Subject,
)

__all__ = [
    "ActionType",
    "AuditEvent",
    "AuditSink",
    "ConsoleApprovalManager",
    "AuthorizationDecision",
    "AuthorizationRequest",
    "DecisionEffect",
    "InMemoryAuditSink",
    "NullAuditSink",
    "OutputGuard",
    "Resource",
    "ResourceAccessError",
    "ResourceGuard",
    "ResourceSet",
    "RejectAllApprovalManager",
    "SecurityManager",
    "SecurityPolicy",
    "Subject",
    "approval_fingerprint",
    "build_approval_request",
]
from .approval import (
    ConsoleApprovalManager,
    RejectAllApprovalManager,
    approval_fingerprint,
    build_approval_request,
)
