"""与具体界面无关的 Razor Agent 运行时。

CLI、TUI 和 GUI 都应通过本模块共享同一个运行入口：它负责应用生命周期、
会话 ID、Agent 创建、流式增量回调、取消令牌和会话历史读取，但不依赖
终端、Tk、Web 或任何特定前端。

当前实现是同步 API。TUI/GUI 如需避免阻塞界面线程，应在自己的工作线程中
调用 `run_turn`；未来也可以在不改变 Agent Core 的情况下增加异步包装。
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv

from agent.adapters.base import DeltaCallback
from agent.bootstrap import ApplicationContainer, build_application
from agent.config.config_loader import AppConfig, DEFAULT_CONFIG_DIR
from agent.core.agent_loop import AgentRunResult
from agent.domain.common import Message
from agent.domain.execution import CancellationToken, TaskBudget
from agent.factory.model_factory import ClientFactory
from agent.security.approval import ApprovalManager


class AgentRuntime:
    """供所有前端复用的同步 Agent 运行时。

    运行时通过构造参数接收 `ApplicationContainer`，或通过 `from_config`
    创建完整应用。安全审批器由前端注入：CLI 注入控制台审批器，未来 TUI/GUI
    可注入对话框或通知式审批器，而 Agent Core 与 ToolExecutor 保持不变。
    """

    def __init__(self, application: ApplicationContainer) -> None:
        """包装已经组装完成的应用容器。"""
        self._application = application
        self._closed = False

    @classmethod
    def from_config(
        cls,
        *,
        config_dir: Path = DEFAULT_CONFIG_DIR,
        env: Mapping[str, str] | None = None,
        client_factory: ClientFactory | None = None,
        data_dir: Path | None = None,
        approval_manager: ApprovalManager | None = None,
        log_level_override: str | None = None,
    ) -> "AgentRuntime":
        """根据配置构建一个完整的共享运行时。

        未显式传入 `env` 时加载 `.env`，这样 CLI、TUI、GUI 不必各自重复
        处理环境变量。未提供 approval_manager 时，bootstrap 会使用默认
        拒绝策略。
        """
        if env is None:
            load_dotenv()
        application = build_application(
            config_dir=config_dir,
            env=env,
            client_factory=client_factory,
            data_dir=data_dir,
            approval_manager=approval_manager,
            log_level_override=log_level_override,
        )
        return cls(application)

    @property
    def config(self) -> AppConfig:
        """返回只读应用配置，供前端展示模型、会话和界面选项。"""
        return self._application.config

    @property
    def is_closed(self) -> bool:
        """运行时是否已经释放应用资源。"""
        return self._closed

    def model_ids(self) -> tuple[str, ...]:
        """返回按配置 ID 排序的可用模型列表。"""
        return tuple(sorted(self._application.config.models))

    def skill_names(self) -> tuple[str, ...]:
        """返回当前已加载 Skills 的名称，供界面生成选择项。"""
        return tuple(
            skill.name
            for skill in self._application.skill_manager.registry.all()
        )

    def new_conversation_id(self) -> str:
        """生成新会话 ID；前端可在显示会话界面时提前调用。"""
        return str(uuid4())

    def read_messages(self, conversation_id: str) -> tuple[Message, ...]:
        """读取指定会话的持久化消息，供历史视图或恢复界面使用。"""
        self._ensure_open()
        return self._application.message_repository.list(conversation_id)

    def run_turn(
        self,
        prompt: str,
        *,
        conversation_id: str | None = None,
        model_id: str | None = None,
        requested_skills: tuple[str, ...] = (),
        on_delta: DeltaCallback | None = None,
        cancellation: CancellationToken | None = None,
    ) -> AgentRunResult:
        """执行一次用户输入并返回完整结果。

        每次调用都创建新的 Agent 和 task，但复用传入的 conversation_id，
        因此多轮前端可以自然共享历史。`on_delta` 用于以增量方式刷新界面，
        `cancellation` 用于前端主动停止当前轮次；未提供时由 AgentLoop 使用
        配置中的任务总超时。
        """
        self._ensure_open()
        active_conversation_id = (
            conversation_id or self.new_conversation_id()
        )
        task_budget = self._build_cancellable_budget(cancellation)
        agent = self._application.create_agent(
            model_id=model_id,
            conversation_id=active_conversation_id,
            requested_skills=requested_skills,
            on_delta=on_delta,
            task_budget=task_budget,
        )
        return agent.run(prompt)

    def close(self) -> None:
        """释放数据库外的运行时资源；重复调用不会重复释放。"""
        if self._closed:
            return
        self._closed = True
        self._application.close()

    def __enter__(self) -> "AgentRuntime":
        """支持 with 语句管理运行时生命周期。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时关闭运行时。"""
        self.close()

    def _build_cancellable_budget(
        self,
        cancellation: CancellationToken | None,
    ) -> TaskBudget | None:
        """把前端取消令牌转换为 AgentLoop 可识别的 TaskBudget。"""
        if cancellation is None:
            return None
        timeout = float(
            self._application.config.settings.task_timeout_seconds
        )
        return TaskBudget(
            deadline_monotonic=time.monotonic() + timeout,
            cancellation=cancellation,
        )

    def _ensure_open(self) -> None:
        """拒绝在已经关闭的运行时上继续发起请求。"""
        if self._closed:
            raise RuntimeError("AgentRuntime 已关闭")
