from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Mapping, Protocol
from uuid import uuid4

from agent.utils.logger import get_logger

from .types import (
    ApprovalRequest,
    ApprovalStatus,
    AuthorizationRequest,
)

FINGERPRINT_VERSION = 1


class ApprovalManager(Protocol):
    def request_approval(self, request: ApprovalRequest) -> ApprovalStatus: ...


class RejectAllApprovalManager:
    """Safe stub until an interactive approval workflow is implemented."""

    def request_approval(self, request: ApprovalRequest) -> ApprovalStatus:
        get_logger("agent.security.approval").debug(
            "approval_auto_rejected",
            execution_id=request.execution_id,
            tool_name=request.tool_name,
        )
        return ApprovalStatus.REJECTED


class ConsoleApprovalManager:
    def __init__(self, *, input_fn=input, output_fn=print) -> None:
        self.input_fn = input_fn
        self.output_fn = output_fn
        self.logger = get_logger("agent.security.approval")

    def request_approval(self, request: ApprovalRequest) -> ApprovalStatus:
        self.logger.debug(
            "approval_prompt_started",
            execution_id=request.execution_id,
            approval_id=request.approval_id,
            tool_name=request.tool_name,
            action=request.action,
            resource_count=len(request.resource_paths),
            expires_at=(
                request.expires_at.isoformat()
                if request.expires_at is not None
                else None
            ),
        )
        self.output_fn("\n需要用户审批:")
        self.output_fn(f"  工具: {request.tool_name}")
        self.output_fn(f"  动作: {request.action}")
        self.output_fn(f"  Execution: {request.execution_id}")
        if request.resource_paths:
            self.output_fn(f"  资源: {', '.join(request.resource_paths)}")
        if request.argument_summary:
            self.output_fn(f"  参数: {request.argument_summary}")
        self.output_fn(f"  指纹: {request.approval_fingerprint[:16]}...")
        try:
            answer = self.input_fn("允许执行? [y/N] ").strip().lower()
        except EOFError:
            self.logger.debug(
                "approval_input_closed",
                execution_id=request.execution_id,
                approval_id=request.approval_id,
            )
            return ApprovalStatus.REJECTED
        status = (
            ApprovalStatus.APPROVED
            if answer in {"y", "yes"}
            else ApprovalStatus.REJECTED
        )
        self.logger.debug(
            "approval_input_received",
            execution_id=request.execution_id,
            approval_id=request.approval_id,
            status=status.value,
        )
        return status


def build_approval_request(
    request: AuthorizationRequest,
    *,
    expires_at: datetime | None = None,
) -> ApprovalRequest:
    fingerprint = approval_fingerprint(request)
    return ApprovalRequest(
        approval_id=str(uuid4()),
        execution_id=request.execution_id,
        approval_fingerprint=fingerprint,
        status=ApprovalStatus.PENDING,
        tool_name=request.tool_name,
        action=request.action.value,
        resource_paths=tuple(
            sorted(
                resource.canonical_path
                for resource in request.resources.resources
            )
        ),
        argument_summary=_argument_summary(request.arguments),
        expires_at=expires_at,
    )


def approval_fingerprint(request: AuthorizationRequest) -> str:
    payload: dict[str, Any] = {
        "fingerprint_version": FINGERPRINT_VERSION,
        "execution_id": request.execution_id,
        "tool_name": request.tool_name,
        "action": request.action.value,
        "normalized_args": request.arguments,
        "normalized_resources": sorted(
            (
                {
                    "type": resource.resource_type,
                    "canonical_path": resource.canonical_path,
                    "workspace_root": resource.workspace_root,
                    "relative_parts": list(resource.relative_parts),
                    "content_hash": resource.content_hash,
                }
                for resource in request.resources.resources
            ),
            key=lambda item: (
                item["canonical_path"],
                item["type"],
                tuple(item["relative_parts"]),
            ),
        ),
        "subject_id": request.subject.subject_id,
        "task_id": request.task_id,
        "policy_version": request.policy_version,
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _argument_summary(arguments: Mapping[str, Any]) -> str:
    compact = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return compact if len(compact) <= 500 else compact[:497] + "..."
