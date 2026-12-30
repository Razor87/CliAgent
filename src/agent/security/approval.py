"""用户审批交互和审批指纹计算。

审批指纹使用规范化 JSON 覆盖工具、参数、资源、主体、任务和策略版本；
同一审批只能在对应 execution_id 上消费一次。审批内容变化或策略版本
变化都会使指纹失配，运行层必须重新审批。
"""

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
    """向用户呈现审批请求并返回审批状态。"""

    def request_approval(self, request: ApprovalRequest) -> ApprovalStatus:
        """请求用户处理一次审批并返回最终状态。"""
        ...


class RejectAllApprovalManager:
    """默认拒绝所有审批请求的安全桩，适合非交互环境。"""

    def request_approval(self, request: ApprovalRequest) -> ApprovalStatus:
        """记录拒绝事件并返回 REJECTED。"""
        get_logger("agent.security.approval").debug(
            "approval_auto_rejected",
            execution_id=request.execution_id,
            tool_name=request.tool_name,
        )
        return ApprovalStatus.REJECTED


class ConsoleApprovalManager:
    """在标准输入输出中逐项展示操作信息并询问用户。"""

    def __init__(self, *, input_fn=input, output_fn=print) -> None:
        """允许测试注入输入/输出函数，避免依赖真实终端。"""
        self.input_fn = input_fn
        self.output_fn = output_fn
        self.logger = get_logger("agent.security.approval")

    def request_approval(self, request: ApprovalRequest) -> ApprovalStatus:
        """等待一次明确的 y/yes 才批准，其余输入或 EOF 都拒绝。"""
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
    """根据授权请求创建绑定 execution_id 的待审批记录。"""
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
    """计算审批内容指纹。

    使用排序键、紧凑 JSON 和 allow_nan=False，确保等价请求得到相同
    指纹，同时拒绝不可稳定序列化的 NaN/Infinity。
    """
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
    """生成供终端展示的短参数摘要，不写入完整敏感参数。"""
    compact = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return compact if len(compact) <= 500 else compact[:497] + "..."
