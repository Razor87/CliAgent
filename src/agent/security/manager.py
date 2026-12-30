"""把静态安全策略转换为每次操作的具体授权决策。

SecurityManager 只判断主体、动作和资源是否在授权范围内，并生成
AuthorizationCeiling；它不创建容器、不执行工具，也不消费审批。
所有危险动作默认拒绝，需要审批时只返回审批请求。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .policy import SecurityPolicy
from .approval import build_approval_request
from .resource_guard import ResourceGuard
from .types import (
    ActionType,
    AuthorizationDecision,
    AuthorizationRequest,
    DecisionEffect,
    Subject,
)
from agent.domain.execution import (
    AuthorizationCeiling,
    ResourceLimits,
    WorkspaceMode,
)
from agent.utils.logger import get_logger


class SecurityManager:
    """执行本地权限策略并生成不可放宽的执行上限。"""

    def __init__(
        self,
        policy: SecurityPolicy,
        resource_guard: ResourceGuard,
        *,
        policy_version: str = "local",
    ) -> None:
        """保存策略、资源守卫和用于绑定审计的策略版本。"""
        self.policy = policy
        self.resource_guard = resource_guard
        self.policy_version = policy_version

    def authorize(
        self, request: AuthorizationRequest
    ) -> AuthorizationDecision:
        """对一次具体工具调用做授权判断。

        判断顺序是：动作开关 -> 资源集合 -> 工作区边界 -> 执行模式/资源
        上限 -> 审批需求。任一环节不满足都返回 DENY，绝不继续执行。
        """
        get_logger("agent.security").debug(
            "authorization_requested",
            tool_name=request.tool_name,
            action=request.action.value,
            execution_id=request.execution_id,
            resource_count=len(request.resources.resources),
            argument_keys=sorted(request.arguments),
            policy_version=self.policy_version,
        )
        if request.action in {ActionType.READ, ActionType.LIST}:
            if not self.policy.allow_read:
                return self._deny("策略禁止读取")
        elif request.action is ActionType.WRITE:
            if not self.policy.allow_write:
                return self._deny("策略禁止本地文件写入")
        elif request.action is ActionType.DELETE:
            if not self.policy.allow_delete:
                return self._deny("策略禁止本地文件删除")
        elif request.action is ActionType.EXECUTE:
            if not self.policy.allow_command:
                return self._deny("策略未启用 Sandbox 命令执行")
        else:
            return self._deny("未知动作")

        if not request.resources.resources:
            return self._deny("操作缺少可验证资源")
        if not all(
            self.resource_guard.is_allowed(resource)
            for resource in request.resources.resources
        ):
            return self._deny("资源超出授权工作区")

        roots = frozenset(str(root) for root in self.policy.allowed_roots)
        if request.action is ActionType.EXECUTE:
            # 命令只能在沙箱中运行；workspace_write 必须由配置显式开启。
            allowed_modes = frozenset(
                {
                    WorkspaceMode.READ_ONLY,
                    WorkspaceMode.ISOLATED_COPY,
                }
            )
            if self.policy.allow_workspace_write:
                allowed_modes = allowed_modes | {WorkspaceMode.WORKSPACE_WRITE}
            max_resources = self.policy.command_max_resources
            reason = "命令执行位于授权工作区内且必须使用 Sandbox"
        else:
            # 本地文件工具不需要沙箱，因此只允许 read_only 约束。
            allowed_modes = frozenset({WorkspaceMode.READ_ONLY})
            max_resources = ResourceLimits()
            if request.action is ActionType.WRITE:
                reason = "本地受控写入位于授权工作区内"
            elif request.action is ActionType.DELETE:
                reason = "本地受控删除位于授权工作区内"
            else:
                reason = "只读操作位于授权工作区内"

        ceiling = AuthorizationCeiling(
            allowed_workspace_modes=allowed_modes,
            network_enabled=(
                self.policy.allow_network
                if request.action is ActionType.EXECUTE
                else False
            ),
            allowed_mount_roots=roots,
            max_resources=max_resources,
            read_only_rootfs=True,
            run_as_non_root=True,
        )
        requires_approval = (
            request.action is ActionType.EXECUTE
            and self.policy.require_command_approval
        ) or (
            request.action is ActionType.DELETE
            and self.policy.require_delete_approval
        ) or request.requires_approval
        if requires_approval:
            # 审批请求绑定 execution_id 和当前策略版本，后续只能消费一次。
            approval = build_approval_request(
                request,
                expires_at=(
                    datetime.now(timezone.utc)
                    + timedelta(
                        seconds=self.policy.approval_expire_after_seconds
                    )
                ),
            )
            return AuthorizationDecision(
                effect=DecisionEffect.REQUIRE_APPROVAL,
                reason="高风险操作需要用户审批",
                ceiling=ceiling,
                approval_id=approval.approval_id,
                approval=approval,
            )
        decision = AuthorizationDecision(
            effect=DecisionEffect.ALLOW,
            reason=reason,
            ceiling=ceiling,
        )
        get_logger("agent.security").debug(
            "authorization_allowed",
            tool_name=request.tool_name,
            action=request.action.value,
            execution_id=request.execution_id,
            allowed_workspace_modes=sorted(
                mode.value for mode in ceiling.allowed_workspace_modes
            ),
            network_enabled=ceiling.network_enabled,
        )
        return decision

    @staticmethod
    def _deny(reason: str) -> AuthorizationDecision:
        """构造不含任何执行能力上限的拒绝决策。"""
        return AuthorizationDecision(
            effect=DecisionEffect.DENY,
            reason=reason,
        )
