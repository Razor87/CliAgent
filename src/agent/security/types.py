from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Mapping

from agent.domain.execution import AuthorizationCeiling


class ActionType(str, Enum):
    READ = "read"
    LIST = "list"
    WRITE = "write"
    DELETE = "delete"
    EXECUTE = "execute"


class DecisionEffect(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    CONSUMED = "consumed"
    REJECTED = "rejected"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class Subject:
    subject_id: str
    subject_type: str = "agent"


@dataclass(frozen=True, slots=True)
class Resource:
    resource_type: str
    canonical_path: str
    workspace_root: str
    relative_parts: tuple[str, ...]
    content_hash: str | None = None


@dataclass(frozen=True, slots=True)
class ResourceSet:
    resources: tuple[Resource, ...] = ()


@dataclass(frozen=True, slots=True)
class AuthorizationRequest:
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
    effect: DecisionEffect
    reason: str
    ceiling: AuthorizationCeiling | None = None
    approval_id: str | None = None
    approval: ApprovalRequest | None = None


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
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
