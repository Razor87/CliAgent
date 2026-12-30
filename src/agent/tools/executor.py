"""工具调用执行编排和安全执行状态机。

ToolExecutor 是模型工具请求与真实副作用之间的唯一通道。它按固定顺序
完成参数校验、资源解析、SecurityManager 授权、审批、资源复核、高风险
执行前审计、状态预留、实际执行、输出脱敏和结果审计。任何一步失败都
转为明确的拒绝/取消/失败状态，不允许绕过授权直接执行。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from agent.domain.common import ToolCall, ToolDefinition
from agent.domain.execution import (
    ExecutionMode,
    ExecutionRecord,
    ExecutionStatus,
    SandboxCommand,
)
from agent.sandbox.runner import SandboxRunner
from agent.sandbox.types import SandboxResult
from agent.security.audit import AuditSink
from agent.security.approval import ApprovalManager
from agent.security.manager import SecurityManager
from agent.security.output_guard import OutputGuard
from agent.security.resource_guard import ResourceAccessError
from agent.security.types import (
    AuditEvent,
    ApprovalStatus,
    AuthorizationDecision,
    AuthorizationRequest,
    DecisionEffect,
    ResourceSet,
    Subject,
)
from agent.storage.interfaces import (
    ApprovalRepository,
    ExecutionRepository,
    SkillInvocationRecord,
    SkillInvocationRepository,
)
from agent.utils.exceptions import (
    SandboxError,
    SandboxUnavailableError,
    TaskTimeoutError,
    ToolExecutionError,
    ToolValidationError,
)
from agent.utils.logger import get_logger

from .registry import ToolRegistry
from .spec import (
    ToolContext,
    ToolInvocation,
    ToolResult,
    ToolRisk,
    validate_arguments,
)


class ToolExecutor:
    """执行工具调用并维护 ExecutionRecord 的完整生命周期。"""

    def __init__(
        self,
        registry: ToolRegistry,
        security_manager: SecurityManager,
        audit_sink: AuditSink,
        execution_repository: ExecutionRepository,
        output_guard: OutputGuard | None = None,
        sandbox_runner: SandboxRunner | None = None,
        approval_repository: ApprovalRepository | None = None,
        approval_manager: ApprovalManager | None = None,
        skill_invocation_repository: SkillInvocationRepository | None = None,
        instance_id: str = "local",
        execution_lease_seconds: int = 900,
    ) -> None:
        """保存安全、审计、仓储和沙箱依赖，校验实例与租约参数。"""
        if not instance_id:
            raise ValueError("instance_id 不能为空")
        if execution_lease_seconds <= 0:
            raise ValueError("execution_lease_seconds 必须大于 0")
        self.registry = registry
        self.security_manager = security_manager
        self.audit_sink = audit_sink
        self.execution_repository = execution_repository
        self.output_guard = output_guard or OutputGuard()
        self.sandbox_runner = sandbox_runner
        self.approval_repository = approval_repository
        self.approval_manager = approval_manager
        self.skill_invocation_repository = skill_invocation_repository
        self.instance_id = instance_id
        self.execution_lease_seconds = execution_lease_seconds
        self.logger = get_logger("agent.tool_executor")

    def tool_definitions(self) -> tuple[ToolDefinition, ...]:
        """返回发送给模型的工具 Schema 列表。"""
        return self.registry.definitions()

    def close_task(self, task_id: str | None) -> None:
        """释放任务拥有的沙箱会话、Compose 服务和隔离副本。"""
        if task_id and self.sandbox_runner is not None:
            self.sandbox_runner.close_task(task_id)

    def execute(
        self,
        tool_call: ToolCall,
        context: ToolContext,
    ) -> ToolResult:
        """执行一次工具调用，并在结束后记录 Skill 脚本调用。"""
        result = self._execute(tool_call, context)
        self._record_skill_invocation(tool_call, context, result)
        return result

    def _execute(
        self,
        tool_call: ToolCall,
        context: ToolContext,
    ) -> ToolResult:
        """按 fail-closed 顺序执行工具调用。

        函数前半部分只做检查与预留，不产生业务副作用；只有授权、审批消费
        和高风险审计屏障全部完成后，才进入 handler 或 SandboxRunner。
        """
        execution_id = str(uuid4())
        logical_call_id = str(uuid4())
        idempotency_key = _idempotency_key(
            tool_call,
            context=context,
            logical_call_id=logical_call_id,
        )
        trace_id = context.trace_id or context.task_id or execution_id
        span_id = str(uuid4())
        self.logger.debug(
            "tool_execution_created",
            execution_id=execution_id,
            tool_name=tool_call.name,
            trace_id=trace_id,
            span_id=span_id,
            conversation_id=context.conversation_id,
            task_id=context.task_id,
            argument_keys=sorted(tool_call.arguments),
            instance_id=self.instance_id,
        )
        now = datetime.now(timezone.utc)
        self.execution_repository.create(
            ExecutionRecord(
                execution_id=execution_id,
                tool_name=tool_call.name,
                status=ExecutionStatus.PENDING,
                task_id=context.task_id,
                conversation_id=context.conversation_id,
                logical_call_id=logical_call_id,
                model_tool_call_id=tool_call.id,
                idempotency_key=idempotency_key,
                owner_instance_id=self.instance_id,
                created_at=now,
                updated_at=now,
            )
        )
        stop_reason = _task_stop_reason(context)
        # 任务已取消/超时时，连未知工具和参数校验都不继续。
        if stop_reason is not None:
            error_code, reason = stop_reason
            return self._cancel_for_task(
                execution_id=execution_id,
                tool_name=tool_call.name,
                expected=ExecutionStatus.PENDING,
                error_code=error_code,
                reason=reason,
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )

        try:
            spec = self.registry.get(tool_call.name)
        except KeyError as exc:
            return self._deny(
                execution_id,
                tool_call.name,
                "unknown_tool",
                str(exc),
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )

        arguments = dict(tool_call.arguments)
        try:
            validate_arguments(spec.parameters, arguments)
        except ToolValidationError as exc:
            return self._deny(
                execution_id,
                tool_call.name,
                "invalid_tool_call",
                str(exc),
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )

        try:
            resources = spec.resource_resolver(arguments, context)
        except ResourceAccessError as exc:
            return self._deny(
                execution_id,
                tool_call.name,
                "resource_denied",
                str(exc),
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )
        self.logger.debug(
            "tool_resources_resolved",
            execution_id=execution_id,
            tool_name=spec.name,
            action=spec.action.value,
            risk=spec.risk.value,
            execution_mode=spec.execution_mode.value,
            resource_count=len(resources.resources),
            resource_types=[
                resource.resource_type for resource in resources.resources
            ],
            has_content_hash=[
                resource.content_hash is not None
                for resource in resources.resources
            ],
        )

        request = AuthorizationRequest(
            subject=Subject(subject_id="agent", subject_type="agent"),
            execution_id=execution_id,
            tool_name=spec.name,
            action=spec.action,
            resources=resources,
            arguments=arguments,
            task_id=context.task_id,
            conversation_id=context.conversation_id,
            policy_version=self.security_manager.policy_version,
            requires_approval=spec.requires_approval,
        )
        decision = self.security_manager.authorize(request)
        self.logger.debug(
            "tool_authorization_decided",
            execution_id=execution_id,
            tool_name=spec.name,
            effect=decision.effect.value,
            has_ceiling=decision.ceiling is not None,
            has_approval=decision.approval is not None,
        )
        if decision.effect is DecisionEffect.REQUIRE_APPROVAL:
            # 审批请求先持久化，审批结果只对当前 execution_id 生效。
            denied = self._request_approval(
                decision,
                execution_id=execution_id,
                tool_name=spec.name,
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )
            if denied is not None:
                return denied
        elif decision.effect is not DecisionEffect.ALLOW:
            return self._deny(
                execution_id,
                tool_call.name,
                decision.effect.value,
                decision.reason,
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )

        stop_reason = _task_stop_reason(context)
        if stop_reason is not None:
            error_code, reason = stop_reason
            self._expire_approved_approval(decision)
            return self._cancel_for_task(
                execution_id=execution_id,
                tool_name=tool_call.name,
                expected=ExecutionStatus.PENDING,
                error_code=error_code,
                reason=reason,
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )
        try:
            revalidated_resources = spec.resource_resolver(
                arguments,
                context,
            )
        except ResourceAccessError as exc:
            safe_error = self.output_guard.sanitize(str(exc))
            self._expire_approved_approval(decision)
            return self._cancel_for_task(
                execution_id=execution_id,
                tool_name=spec.name,
                expected=ExecutionStatus.PENDING,
                error_code="resource_changed",
                reason=safe_error,
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )
        if revalidated_resources != resources:
            # 审批等待期间文件内容/范围变化时，旧授权立即失效。
            self._expire_approved_approval(decision)
            return self._cancel_for_task(
                execution_id=execution_id,
                tool_name=spec.name,
                expected=ExecutionStatus.PENDING,
                error_code="resource_changed",
                reason="审批后资源内容或范围发生变化，已取消执行",
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )
        resources = revalidated_resources
        self.execution_repository.transition(
            execution_id,
            expected=ExecutionStatus.PENDING,
            target=ExecutionStatus.AUTHORIZED,
        )
        if decision.effect is DecisionEffect.REQUIRE_APPROVAL:
            if (
                self.approval_repository is None
                or decision.approval is None
            ):
                self.execution_repository.transition(
                    execution_id,
                    expected=ExecutionStatus.AUTHORIZED,
                    target=ExecutionStatus.CANCELLED,
                    error="approval_repository_unavailable",
                )
                self._audit(
                    event_type="approval_unavailable",
                    execution_id=execution_id,
                    tool_name=spec.name,
                    decision=decision.effect.value,
                    status=ExecutionStatus.CANCELLED.value,
                    reason="审批仓库不可用",
                    trace_id=trace_id,
                    span_id=span_id,
                    context=context,
                )
                return ToolResult(
                    execution_id=execution_id,
                    success=False,
                    content="审批仓库不可用，已取消执行",
                    error_code="approval_unavailable",
                )
            try:
                # 条件 UPDATE 原子消费审批，避免一次批准被多个执行复用。
                self.approval_repository.consume(
                    decision.approval.approval_id,
                    execution_id=execution_id,
                    approval_fingerprint=decision.approval.approval_fingerprint,
                )
            except ValueError as exc:
                safe_error = self.output_guard.sanitize(str(exc))
                self.execution_repository.transition(
                    execution_id,
                    expected=ExecutionStatus.AUTHORIZED,
                    target=ExecutionStatus.CANCELLED,
                    error=safe_error,
                    result_summary=_result_summary(safe_error),
                )
                self._audit(
                    event_type="approval_invalid",
                    execution_id=execution_id,
                    tool_name=spec.name,
                    decision=decision.effect.value,
                    status=ExecutionStatus.CANCELLED.value,
                    reason=safe_error,
                    trace_id=trace_id,
                    span_id=span_id,
                    context=context,
                )
                return ToolResult(
                    execution_id=execution_id,
                    success=False,
                    content=safe_error,
                    error_code="approval_invalid",
                )
        self._audit(
            event_type="execution_authorized",
            execution_id=execution_id,
            tool_name=spec.name,
            decision=decision.effect.value,
            reason=decision.reason,
            resources=resources,
            trace_id=trace_id,
            span_id=span_id,
            context=context,
        )
        if spec.risk is ToolRisk.HIGH:
            try:
                # 高风险操作必须先成功落审计，再允许进入 EXECUTING。
                self._audit(
                    event_type="high_risk_pre_execution",
                    execution_id=execution_id,
                    tool_name=spec.name,
                    decision=decision.effect.value,
                    reason="高风险操作执行前审计屏障",
                    resources=resources,
                    trace_id=trace_id,
                    span_id=span_id,
                    context=context,
                )
            except Exception as exc:
                self.execution_repository.transition(
                    execution_id,
                    expected=ExecutionStatus.AUTHORIZED,
                    target=ExecutionStatus.CANCELLED,
                    error=f"pre_audit_failed: {exc}",
                )
                self.logger.error(
                    "pre_execution_audit_failed",
                    execution_id=execution_id,
                    tool_name=spec.name,
                    trace_id=trace_id,
                    span_id=span_id,
                    conversation_id=context.conversation_id,
                    task_id=context.task_id,
                    error_type=type(exc).__name__,
                )
                return ToolResult(
                    execution_id=execution_id,
                    success=False,
                    content="执行前审计失败，已取消执行",
                    error_code="audit_unavailable",
                )
        self.execution_repository.transition(
            execution_id,
            expected=ExecutionStatus.AUTHORIZED,
            target=ExecutionStatus.EXECUTING,
            owner_instance_id=self.instance_id,
            lease_expires_at=(
                datetime.now(timezone.utc)
                + timedelta(seconds=self.execution_lease_seconds)
            ),
        )
        self._audit(
            event_type="execution_started",
            execution_id=execution_id,
            tool_name=spec.name,
            resources=resources,
            trace_id=trace_id,
            span_id=span_id,
            context=context,
        )
        stop_reason = _task_stop_reason(context)
        if stop_reason is not None:
            error_code, reason = stop_reason
            return self._cancel_for_task(
                execution_id=execution_id,
                tool_name=spec.name,
                expected=ExecutionStatus.EXECUTING,
                error_code=error_code,
                reason=reason,
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )

        invocation = ToolInvocation(
            arguments=arguments,
            context=context,
            resources=resources,
            execution_id=execution_id,
        )
        self.logger.debug(
            "tool_handler_started",
            execution_id=execution_id,
            tool_name=spec.name,
            execution_mode=spec.execution_mode.value,
        )
        try:
            handler_output = spec.handler(invocation)
            if spec.execution_mode is ExecutionMode.LOCAL:
                if not isinstance(handler_output, str):
                    raise ToolExecutionError("本地工具必须返回文本结果")
                content = handler_output
                success = True
                error_code: str | None = None
                terminal_status = ExecutionStatus.SUCCEEDED
            elif spec.execution_mode is ExecutionMode.SANDBOX:
                # Handler 只能返回 SandboxCommand；真正执行由受控 Runner 完成。
                if self.sandbox_runner is None:
                    raise SandboxUnavailableError("Sandbox Runner 未配置")
                if not isinstance(handler_output, SandboxCommand):
                    raise ToolExecutionError("Sandbox 工具未返回可信命令请求")
                if decision.ceiling is None:
                    raise SandboxError("Sandbox 授权缺少 AuthorizationCeiling")
                labels = {
                    key: value
                    for key, value in {
                        "agent.execution_id": execution_id,
                        "agent.task_id": context.task_id,
                        "agent.conversation_id": context.conversation_id,
                        "agent.trace_id": trace_id,
                    }.items()
                    if value
                }
                sandbox_result = self.sandbox_runner.run(
                    handler_output,
                    ceiling=decision.ceiling,
                    execution_id=execution_id,
                    labels=labels,
                    remaining_timeout_seconds=_remaining_task_seconds(
                        context
                    ),
                )
                self.logger.debug(
                    "sandbox_handler_finished",
                    execution_id=execution_id,
                    sandbox_id=sandbox_result.sandbox_id,
                    exit_code=sandbox_result.exit_code,
                    timed_out=sandbox_result.timed_out,
                    output_truncated=sandbox_result.output_truncated,
                    duration_ms=sandbox_result.duration_ms,
                    stdout_chars=len(sandbox_result.stdout),
                    stderr_chars=len(sandbox_result.stderr),
                )
                self.execution_repository.attach_backend(
                    execution_id,
                    backend_type="sandbox",
                    backend_execution_id=sandbox_result.sandbox_id,
                    backend_labels=labels,
                )
                content = _format_sandbox_result(sandbox_result)
                success = (
                    sandbox_result.exit_code == 0
                    and not sandbox_result.timed_out
                    and not sandbox_result.output_truncated
                )
                if sandbox_result.timed_out:
                    # 超时可能已经产生副作用，因此终态必须保留为 UNKNOWN。
                    error_code = "sandbox_timeout"
                    terminal_status = ExecutionStatus.UNKNOWN
                elif sandbox_result.output_truncated:
                    error_code = "output_truncated"
                    terminal_status = ExecutionStatus.FAILED
                elif not success:
                    error_code = "command_failed"
                    terminal_status = ExecutionStatus.FAILED
                else:
                    error_code = None
                    terminal_status = ExecutionStatus.SUCCEEDED
            else:
                raise ToolExecutionError(
                    f"当前阶段不支持执行模式: {spec.execution_mode.value}"
                )
        except TaskTimeoutError as exc:
            return self._cancel_for_task(
                execution_id=execution_id,
                tool_name=spec.name,
                expected=ExecutionStatus.EXECUTING,
                error_code="task_timeout",
                reason=str(exc),
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )
        except (
            ToolExecutionError,
            ResourceAccessError,
            OSError,
            SandboxError,
        ) as exc:
            # 本地 handler 或沙箱基础设施异常统一失败，错误文本先脱敏。
            safe_error = self.output_guard.sanitize(str(exc))
            summary = _result_summary(safe_error)
            self.execution_repository.transition(
                execution_id,
                expected=ExecutionStatus.EXECUTING,
                target=ExecutionStatus.FAILED,
                error=safe_error,
                result_summary=summary,
            )
            self._audit(
                event_type="execution_failed",
                execution_id=execution_id,
                tool_name=spec.name,
                status=ExecutionStatus.FAILED.value,
                reason=safe_error,
                resources=resources,
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )
            return ToolResult(
                execution_id=execution_id,
                success=False,
                content=safe_error,
                error_code="execution_failed",
            )

        safe_content = self.output_guard.sanitize(content)
        summary = _result_summary(safe_content)
        self.logger.debug(
            "tool_output_processed",
            execution_id=execution_id,
            tool_name=spec.name,
            raw_chars=len(content),
            safe_chars=len(safe_content),
            result_summary_chars=len(summary or ""),
        )
        if success:
            self.execution_repository.transition(
                execution_id,
                expected=ExecutionStatus.EXECUTING,
                target=ExecutionStatus.SUCCEEDED,
                result_summary=summary,
            )
            self._audit(
                event_type="execution_succeeded",
                execution_id=execution_id,
                tool_name=spec.name,
                status=ExecutionStatus.SUCCEEDED.value,
                resources=resources,
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )
        else:
            self.execution_repository.transition(
                execution_id,
                expected=ExecutionStatus.EXECUTING,
                target=terminal_status,
                error=error_code,
                result_summary=summary,
            )
            self._audit(
                event_type=(
                    "execution_outcome_unknown"
                    if terminal_status is ExecutionStatus.UNKNOWN
                    else "execution_failed"
                ),
                execution_id=execution_id,
                tool_name=spec.name,
                status=terminal_status.value,
                reason=error_code,
                resources=resources,
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )
        return ToolResult(
            execution_id=execution_id,
            success=success,
            content=safe_content,
            error_code=error_code,
        )

    def _cancel_for_task(
        self,
        *,
        execution_id: str,
        tool_name: str,
        expected: ExecutionStatus,
        error_code: str,
        reason: str,
        trace_id: str | None,
        span_id: str | None,
        context: ToolContext,
    ) -> ToolResult:
        """把任务取消/超时转换成终态 CANCELLED，并记录审计。"""
        safe_reason = self.output_guard.sanitize(reason)
        self.execution_repository.transition(
            execution_id,
            expected=expected,
            target=ExecutionStatus.CANCELLED,
            error=safe_reason,
            result_summary=_result_summary(safe_reason),
        )
        self._audit(
            event_type="execution_cancelled",
            execution_id=execution_id,
            tool_name=tool_name,
            decision=DecisionEffect.DENY.value,
            status=ExecutionStatus.CANCELLED.value,
            reason=safe_reason,
            trace_id=trace_id,
            span_id=span_id,
            context=context,
        )
        return ToolResult(
            execution_id=execution_id,
            success=False,
            content=safe_reason,
            error_code=error_code,
        )

    def _expire_approved_approval(
        self,
        decision: AuthorizationDecision,
    ) -> None:
        """尽力把已批准但未消费的审批转为过期；状态冲突时保持原状。"""
        approval = decision.approval
        if (
            approval is None
            or self.approval_repository is None
            or approval.status is not ApprovalStatus.PENDING
        ):
            return
        try:
            self.approval_repository.update_status(
                approval.approval_id,
                expected=ApprovalStatus.APPROVED,
                target=ApprovalStatus.EXPIRED,
            )
        except (KeyError, ValueError, RuntimeError):
            return

    def _record_skill_invocation(
        self,
        tool_call: ToolCall,
        context: ToolContext,
        result: ToolResult,
    ) -> None:
        """为 run_skill_script 记录快照哈希、脚本路径和成功/失败状态。"""
        if (
            tool_call.name != "run_skill_script"
            or self.skill_invocation_repository is None
        ):
            return
        skill_id = tool_call.arguments.get("skill_id")
        script_path = tool_call.arguments.get("script")
        if not isinstance(skill_id, str) or not isinstance(script_path, str):
            return
        runtime = context.skill_snapshots.get(skill_id)
        if runtime is None:
            return
        self.skill_invocation_repository.record(
            SkillInvocationRecord(
                skill_id=skill_id,
                skill_version=runtime.version,
                manifest_hash=runtime.manifest_hash,
                call_mode=runtime.call_mode,
                task_id=context.task_id,
                execution_id=result.execution_id,
                script_path=script_path,
                status="succeeded" if result.success else "failed",
            )
        )

    def _request_approval(
        self,
        decision: AuthorizationDecision,
        *,
        execution_id: str,
        tool_name: str,
        trace_id: str | None = None,
        span_id: str | None = None,
        context: ToolContext | None = None,
    ) -> ToolResult | None:
        """持久化审批请求并等待用户输入。

        只有 APPROVED 才返回 None 继续执行；拒绝、过期、异常或审批通道缺失
        都会转成 DENY 结果，默认不执行。
        """
        approval = decision.approval
        if (
            approval is None
            or self.approval_repository is None
            or self.approval_manager is None
        ):
            return self._deny(
                execution_id,
                tool_name,
                "approval_unavailable",
                "该操作需要审批，但审批通道不可用",
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )

        self.approval_repository.create(approval)
        self.logger.debug(
            "approval_requested",
            execution_id=execution_id,
            approval_id=approval.approval_id,
            tool_name=tool_name,
            resource_count=len(approval.resource_paths),
            expires_at=(
                approval.expires_at.isoformat()
                if approval.expires_at is not None
                else None
            ),
        )
        try:
            status = self.approval_manager.request_approval(approval)
        except Exception:
            # 审批交互异常不能视为批准。
            status = ApprovalStatus.REJECTED
        self.logger.debug(
            "approval_response_received",
            execution_id=execution_id,
            approval_id=approval.approval_id,
            status=status.value,
        )

        if status is ApprovalStatus.APPROVED:
            self.approval_repository.update_status(
                approval.approval_id,
                expected=ApprovalStatus.PENDING,
                target=ApprovalStatus.APPROVED,
                approved_by="user",
            )
            self._audit(
                event_type="approval_approved",
                execution_id=execution_id,
                tool_name=tool_name,
                decision=decision.effect.value,
                reason="用户已批准",
                trace_id=trace_id,
                span_id=span_id,
                context=context,
            )
            return None

        target = (
            status
            if status
            in {ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED}
            else ApprovalStatus.REJECTED
        )
        self.approval_repository.update_status(
            approval.approval_id,
            expected=ApprovalStatus.PENDING,
            target=target,
        )
        return self._deny(
            execution_id,
            tool_name,
            f"approval_{target.value}",
            "用户未批准该操作",
            trace_id=trace_id,
            span_id=span_id,
            context=context,
        )

    def _deny(
        self,
        execution_id: str,
        tool_name: str,
        error_code: str,
        reason: str,
        *,
        trace_id: str | None = None,
        span_id: str | None = None,
        context: ToolContext | None = None,
    ) -> ToolResult:
        """记录执行 PENDING -> DENIED 及拒绝审计。"""
        safe_reason = self.output_guard.sanitize(reason)
        self.execution_repository.transition(
            execution_id,
            expected=ExecutionStatus.PENDING,
            target=ExecutionStatus.DENIED,
            error=safe_reason,
            result_summary=_result_summary(safe_reason),
        )
        self._audit(
            event_type="execution_denied",
            execution_id=execution_id,
            tool_name=tool_name,
            decision=DecisionEffect.DENY.value,
            reason=safe_reason,
            trace_id=trace_id,
            span_id=span_id,
            context=context,
        )
        return ToolResult(
            execution_id=execution_id,
            success=False,
            content=safe_reason,
            error_code=error_code,
        )

    def _audit(
        self,
        *,
        event_type: str,
        execution_id: str,
        tool_name: str,
        decision: str | None = None,
        reason: str | None = None,
        status: str | None = None,
        resources: ResourceSet | None = None,
        trace_id: str | None = None,
        span_id: str | None = None,
        context: ToolContext | None = None,
    ) -> None:
        """写入一条审计事件并输出不含正文的日志摘要。"""
        self.audit_sink.record(
            AuditEvent(
                event_type=event_type,
                execution_id=execution_id,
                tool_name=tool_name,
                policy_version=self.security_manager.policy_version,
                trace_id=trace_id,
                span_id=span_id,
                decision=decision,
                reason=reason,
                status=status,
                resource_paths=tuple(
                    resource.canonical_path
                    for resource in (
                        resources.resources if resources else ()
                    )
                ),
                timestamp=datetime.now(timezone.utc),
            )
        )
        self.logger.info(
            event_type,
            execution_id=execution_id,
            tool_name=tool_name,
            policy_version=self.security_manager.policy_version,
            trace_id=trace_id,
            span_id=span_id,
            decision=decision,
            status=status,
            conversation_id=(
                context.conversation_id if context is not None else None
            ),
            task_id=context.task_id if context is not None else None,
        )


def _format_sandbox_result(result: SandboxResult) -> str:
    """把结构化沙箱结果格式化为模型可读文本。"""
    parts = [
        f"exit_code={result.exit_code}",
        f"timed_out={str(result.timed_out).lower()}",
        f"output_truncated={str(result.output_truncated).lower()}",
    ]
    if result.stdout:
        parts.append(f"stdout:\n{result.stdout}")
    if result.stderr:
        parts.append(f"stderr:\n{result.stderr}")
    if result.output_truncated:
        parts.append("\n...[output truncated]")
    return "\n".join(parts)


def _task_stop_reason(
    context: ToolContext,
) -> tuple[str, str] | None:
    """返回任务取消或超时的错误码和原因；仍可继续时返回 None。"""
    budget = context.task_budget
    if budget is None:
        return None
    if budget.is_cancelled:
        return "task_cancelled", "任务已取消"
    remaining = budget.remaining_seconds()
    if remaining is not None and remaining <= 0:
        return "task_timeout", "任务超过总时间预算"
    return None


def _result_summary(content: str, *, limit: int = 512) -> str | None:
    """生成有上限的执行结果摘要，供持久化记录使用。"""
    if not content:
        return None
    if len(content) <= limit:
        return content
    marker = "...[summary truncated]"
    return content[: max(0, limit - len(marker))] + marker


def _remaining_task_seconds(
    context: ToolContext,
) -> float | None:
    """把任务剩余时间传给沙箱 Runner，确保命令受总截止时间约束。"""
    budget = context.task_budget
    if budget is None:
        return None
    return budget.remaining_seconds()


def _idempotency_key(
    tool_call: ToolCall,
    *,
    context: ToolContext,
    logical_call_id: str,
) -> str | None:
    """对调用作用域、工具名和参数生成稳定 JSON 哈希；不可序列化时返回 None。"""
    try:
        canonical = json.dumps(
            {
                "scope": {
                    "conversation_id": context.conversation_id,
                    "task_id": context.task_id,
                },
                "logical_call_id": logical_call_id,
                "tool_name": tool_call.name,
                "arguments": dict(tool_call.arguments),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
