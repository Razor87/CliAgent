from __future__ import annotations

from uuid import uuid4

from agent.adapters.base import DeltaCallback, ModelAdapter
from agent.context.context_manager import ContextManager
from agent.context.token_counter import TokenCounter
from agent.skills.skill_manager import SkillManager
from agent.storage.interfaces import MessageRepository
from agent.tools.executor import ToolExecutor
from agent.tools.spec import ToolContext
from agent.utils.logger import get_logger

from .agent_loop import AgentLoop, AgentRunResult
from .message_manager import MessageManager
from .model_retry import ModelRetryPolicy


class Agent:
    def __init__(
        self,
        *,
        adapter: ModelAdapter,
        tool_executor: ToolExecutor,
        tool_context: ToolContext,
        token_counter: TokenCounter | None = None,
        context_manager: ContextManager | None = None,
        skill_manager: SkillManager | None = None,
        requested_skills: tuple[str, ...] = (),
        on_delta: DeltaCallback | None = None,
        max_iterations: int = 8,
        model_retry: ModelRetryPolicy | None = None,
        task_timeout_seconds: float | None = None,
        conversation_id: str | None = None,
        message_repository: MessageRepository | None = None,
    ) -> None:
        self.adapter = adapter
        self.tool_executor = tool_executor
        self.tool_context = tool_context
        self.token_counter = token_counter
        self.context_manager = context_manager
        self.skill_manager = skill_manager
        self.requested_skills = requested_skills
        self.on_delta = on_delta
        self.max_iterations = max_iterations
        self.model_retry = model_retry
        self.task_timeout_seconds = task_timeout_seconds
        self.conversation_id = conversation_id
        self.message_repository = message_repository
        self.logger = get_logger(
            "agent.core.agent",
            model_id=adapter.config.config_id,
        )

    def run(self, prompt: str) -> AgentRunResult:
        context = self.tool_context
        system_messages = ()
        skill_snapshots = {}
        if self.skill_manager is not None:
            selected = self.skill_manager.select_for_prompt(
                prompt,
                manual_names=self.requested_skills,
            )
            loaded = self.skill_manager.load_selected(selected)
            system_messages = self.skill_manager.build_system_messages(loaded)
            skill_snapshots = self.skill_manager.runtime_map(loaded)
            self.logger.debug(
                "skills_selected",
                requested=len(self.requested_skills),
                selected=[item.name for item in selected],
                loaded=len(loaded),
            )
        task_id = context.task_id or str(uuid4())
        trace_id = context.trace_id or uuid4().hex
        context = ToolContext(
            workspace_root=context.workspace_root,
            resource_guard=context.resource_guard,
            conversation_id=context.conversation_id,
            task_id=task_id,
            trace_id=trace_id,
            task_budget=context.task_budget,
            skill_snapshots=skill_snapshots,
        )
        if self.conversation_id and context.conversation_id != self.conversation_id:
            context = ToolContext(
                workspace_root=context.workspace_root,
                resource_guard=context.resource_guard,
                conversation_id=self.conversation_id,
                task_id=task_id,
                trace_id=trace_id,
                task_budget=context.task_budget,
                skill_snapshots=skill_snapshots,
            )
        message_manager = None
        if self.conversation_id and self.message_repository is not None:
            repository = self.message_repository
            conversation_id = self.conversation_id
            message_manager = MessageManager(
                initial=repository.list(conversation_id),
                on_append=lambda message: repository.append(
                    conversation_id, message
                ),
            )
            self.logger.debug(
                "conversation_loaded",
                message_count=len(message_manager.messages),
            )
        loop = AgentLoop(
            adapter=self.adapter,
            tool_executor=self.tool_executor,
            tool_context=context,
            message_manager=message_manager,
            token_counter=self.token_counter,
            context_manager=self.context_manager,
            system_messages=system_messages,
            on_delta=self.on_delta,
            max_iterations=self.max_iterations,
            model_retry=self.model_retry,
            task_timeout_seconds=self.task_timeout_seconds,
        )
        return loop.run(prompt)
