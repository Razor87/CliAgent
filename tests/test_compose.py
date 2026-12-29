from __future__ import annotations

import json

from agent.domain.common import ToolCall
from agent.domain.execution import ExecutionStatus
from agent.sandbox.compose import ComposePlanner
from agent.sandbox.types import ComposeServiceSession
from agent.security.audit import InMemoryAuditSink
from agent.security.approval import ApprovalStatus
from agent.security.manager import SecurityManager
from agent.security.policy import SecurityPolicy
from agent.security.resource_guard import ResourceGuard
from agent.storage.memory import (
    InMemoryApprovalRepository,
    InMemoryExecutionRepository,
)
from agent.tools.builtin import register_compose_tools
from agent.tools.executor import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.spec import ToolContext


IMAGE = "alpine:3.22@sha256:" + "a" * 64


class FakeRunner:
    def __init__(self) -> None:
        self.calls = []
        self.running: set[tuple[str, str]] = set()
        self.health_waits: list[tuple[str, str, float]] = []
        self.completed_waits: list[tuple[str, str, float]] = []

    def start_compose_service(
        self,
        *,
        task_key,
        workspace_root,
        execution_id,
        service,
        labels,
    ):
        self.calls.append(
            (task_key, execution_id, service, labels)
        )
        self.running.add((task_key, service.name))
        return ComposeServiceSession(
            task_key=task_key,
            service_name=service.name,
            container_id=f"service-{len(self.calls)}",
            network_name="agent-compose-test",
        )

    def has_compose_service(self, task_key, service_name) -> bool:
        return (task_key, service_name) in self.running

    def stop_compose_service(self, task_key, service_name) -> bool:
        key = (task_key, service_name)
        if key not in self.running:
            return False
        self.running.remove(key)
        return True

    def wait_compose_service_healthy(
        self,
        task_key,
        service_name,
        *,
        timeout_seconds,
    ) -> None:
        self.health_waits.append(
            (task_key, service_name, timeout_seconds)
        )

    def wait_compose_service_completed(
        self,
        task_key,
        service_name,
        *,
        timeout_seconds,
    ) -> None:
        self.completed_waits.append(
            (task_key, service_name, timeout_seconds)
        )


class ApproveAll:
    def request_approval(self, request):
        return ApprovalStatus.APPROVED


class MutatingApprovalManager:
    def __init__(self, compose_path) -> None:
        self.compose_path = compose_path

    def request_approval(self, request):
        self.compose_path.write_text(
            self.compose_path.read_text(encoding="utf-8").replace(
                "sleep, \"30\"",
                "sleep, \"60\"",
            ),
            encoding="utf-8",
        )
        return ApprovalStatus.APPROVED


def test_compose_planner_accepts_pinned_restricted_services() -> None:
    plan = ComposePlanner().inspect_text(
        f"""
services:
  app:
    image: {IMAGE}
    depends_on:
      - db
    environment:
      - APP_ENV=production
  db:
    image: {IMAGE}
""",
        compose_file="compose.yaml",
    )

    assert plan.policy_compatible
    assert plan.compatible_services == ("app", "db")
    assert plan.services[0].environment_keys == ("APP_ENV",)
    assert "production" not in json.dumps(plan.as_dict())


def test_compose_planner_reports_unsafe_service_fields() -> None:
    plan = ComposePlanner().inspect_text(
        """
services:
  app:
    build: .
    image: example/latest
    privileged: true
    cap_add: [SYS_ADMIN]
    devices: [/dev/null]
    ports: ["8080:80"]
    volumes:
      - /:/host
    env_file: [.env]
    network_mode: host
    pid: host
    security_opt:
      - seccomp=unconfined
    environment:
      API_KEY: super-secret-value
""",
        compose_file="compose.yaml",
    )

    codes = {issue.code for issue in plan.services[0].issues}
    assert not plan.policy_compatible
    assert {
        "unsupported_build",
        "unpinned_image",
        "privileged",
        "capabilities",
        "devices",
        "ports",
        "volumes",
        "env_file",
        "network_mode",
        "host_namespace",
        "security_opt",
    } <= codes
    assert "super-secret-value" not in json.dumps(plan.as_dict())


def test_compose_runtime_spec_keeps_environment_out_of_plan() -> None:
    content = f"""
services:
  app:
    image: {IMAGE}
    command: [sleep, "5"]
    environment:
      APP_ENV: production
"""
    planner = ComposePlanner()
    plan = planner.inspect_text(content, compose_file="compose.yaml")
    runtime = planner.runtime_spec(
        content,
        compose_file="compose.yaml",
        service_name="app",
    )

    assert plan.policy_compatible
    assert runtime.command == ("sleep", "5")
    assert runtime.environment == {"APP_ENV": "production"}
    assert "production" not in json.dumps(plan.as_dict())


def test_compose_runtime_spec_rejects_dynamic_environment() -> None:
    plan = ComposePlanner().inspect_text(
        f"""
services:
  app:
    image: {IMAGE}
    environment:
      TOKEN: "${{HOST_SECRET}}"
""",
        compose_file="compose.yaml",
    )

    assert not plan.policy_compatible
    assert "dynamic_environment" in {
        issue.code for issue in plan.services[0].issues
    }


def test_compose_runtime_specs_start_only_transitive_dependencies() -> None:
    content = f"""
services:
  app:
    image: {IMAGE}
    depends_on: [db, cache]
  db:
    image: {IMAGE}
    depends_on: [base]
  cache:
    image: {IMAGE}
  base:
    image: {IMAGE}
  unrelated:
    image: {IMAGE}
"""

    specs = ComposePlanner().runtime_specs(
        content,
        compose_file="compose.yaml",
        service_name="app",
    )

    assert [spec.name for spec in specs] == [
        "base",
        "db",
        "cache",
        "app",
    ]


def test_compose_rejects_unimplemented_dependency_condition() -> None:
    plan = ComposePlanner().inspect_text(
        f"""
services:
  app:
    image: {IMAGE}
    depends_on:
      db:
          condition: service_failed
  db:
    image: {IMAGE}
""",
        compose_file="compose.yaml",
    )

    codes = {
        issue.code
        for service in plan.services
        for issue in service.issues
    }
    assert "unsupported_dependency_condition" in codes
    assert not plan.policy_compatible


def test_compose_accepts_service_healthy_with_explicit_healthcheck() -> None:
    content = f"""
services:
  app:
    image: {IMAGE}
    depends_on:
      db:
        condition: service_healthy
  db:
    image: {IMAGE}
    healthcheck:
      test: [CMD, nc, -z, 127.0.0.1, "5432"]
      interval: 2s
      timeout: 1s
      retries: 4
      start_period: 500ms
"""
    planner = ComposePlanner()
    plan = planner.inspect_text(content, compose_file="compose.yaml")
    specs = planner.runtime_specs(
        content,
        compose_file="compose.yaml",
        service_name="app",
    )

    assert plan.policy_compatible
    assert [spec.name for spec in specs] == ["db", "app"]
    assert specs[1].dependencies[0].condition == "service_healthy"
    assert specs[0].healthcheck is not None
    assert specs[0].healthcheck.command == "nc -z 127.0.0.1 5432"
    assert specs[0].healthcheck.interval_seconds == 2.0
    assert specs[0].healthcheck.start_period_seconds == 0.5


def test_compose_requires_healthcheck_for_service_healthy() -> None:
    plan = ComposePlanner().inspect_text(
        f"""
services:
  app:
    image: {IMAGE}
    depends_on:
      db:
        condition: service_healthy
  db:
    image: {IMAGE}
""",
        compose_file="compose.yaml",
    )

    codes = {
        issue.code
        for service in plan.services
        for issue in service.issues
    }
    assert "missing_dependency_healthcheck" in codes
    assert not plan.policy_compatible


def test_compose_accepts_completed_dependency_and_rejects_restart() -> None:
    valid = ComposePlanner().inspect_text(
        f"""
services:
  app:
    image: {IMAGE}
    depends_on:
      migrate:
        condition: service_completed_successfully
  migrate:
    image: {IMAGE}
""",
        compose_file="compose.yaml",
    )
    restarted = ComposePlanner().inspect_text(
        f"""
services:
  migrate:
    image: {IMAGE}
    restart: always
""",
        compose_file="compose.yaml",
    )
    bounded_restart = ComposePlanner().runtime_spec(
        f"""
services:
  worker:
    image: {IMAGE}
    restart: on-failure:2
""",
        compose_file="compose.yaml",
        service_name="worker",
    )
    unbounded_restart = ComposePlanner().inspect_text(
        f"""
services:
  worker:
    image: {IMAGE}
    restart: on-failure
""",
        compose_file="compose.yaml",
    )

    assert valid.policy_compatible
    assert not restarted.policy_compatible
    assert "unsupported_restart" in {
        issue.code for issue in restarted.services[0].issues
    }
    assert bounded_restart.restart_policy == "on-failure:2"
    assert not unbounded_restart.policy_compatible


def test_compose_planner_reports_dependency_errors() -> None:
    plan = ComposePlanner().inspect_text(
        f"""
services:
  app:
    image: {IMAGE}
    depends_on: [db, missing]
  db:
    image: {IMAGE}
    depends_on: [app]
""",
        compose_file="compose.yaml",
    )

    codes = {
        issue.code
        for service in plan.services
        for issue in service.issues
    }
    assert "unknown_dependency" in codes
    assert "dependency_cycle" in codes
    assert plan.compatible_services == ()


def test_inspect_compose_tool_uses_resource_guard(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "compose.yaml").write_text(
        f"""
services:
  app:
    image: {IMAGE}
""",
        encoding="utf-8",
    )
    outside = tmp_path / "outside.yaml"
    outside.write_text("services: {}\n", encoding="utf-8")
    guard = ResourceGuard((workspace,))
    registry = ToolRegistry()
    register_compose_tools(registry)
    executor = ToolExecutor(
        registry=registry,
        security_manager=SecurityManager(
            SecurityPolicy(allowed_roots=(workspace,), allow_read=True),
            guard,
        ),
        audit_sink=InMemoryAuditSink(),
        execution_repository=InMemoryExecutionRepository(),
    )
    context = ToolContext(
        workspace_root=workspace,
        resource_guard=guard,
    )

    result = executor.execute(
        ToolCall(
            id="compose-1",
            name="inspect_project_compose",
            arguments={},
        ),
        context,
    )
    escaped = executor.execute(
        ToolCall(
            id="compose-2",
            name="inspect_project_compose",
            arguments={"compose_file": "../outside.yaml"},
        ),
        context,
    )

    assert result.success
    payload = json.loads(result.content)
    assert payload["compose_file"] == "compose.yaml"
    assert payload["policy_compatible"] is True
    assert not escaped.success
    assert escaped.error_code == "resource_denied"


def test_start_compose_service_tool_requires_approval_and_hides_env(
    tmp_path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "compose.yaml").write_text(
        f"""
services:
  db:
    image: {IMAGE}
    command: [sleep, "30"]
    healthcheck:
      test: [CMD, "true"]
      interval: 1s
      timeout: 1s
      retries: 2
  migrate:
    image: {IMAGE}
    command: ["true"]
  app:
    image: {IMAGE}
    depends_on:
      db:
        condition: service_healthy
      migrate:
        condition: service_completed_successfully
    command: [sleep, "30"]
    environment:
      API_KEY: super-secret-value
""",
        encoding="utf-8",
    )
    guard = ResourceGuard((workspace,))
    registry = ToolRegistry()
    runner = FakeRunner()
    register_compose_tools(
        registry,
        runner=runner,
        enable_start=True,
    )
    executions = InMemoryExecutionRepository()
    approvals = InMemoryApprovalRepository()
    executor = ToolExecutor(
        registry=registry,
        security_manager=SecurityManager(
            SecurityPolicy(
                allowed_roots=(workspace,),
                allow_read=True,
                allow_command=True,
                require_command_approval=True,
            ),
            guard,
        ),
        audit_sink=InMemoryAuditSink(),
        execution_repository=executions,
        approval_repository=approvals,
        approval_manager=ApproveAll(),
    )
    context = ToolContext(
        workspace_root=workspace,
        resource_guard=guard,
        task_id="task-compose",
        conversation_id="conv-compose",
        trace_id="trace-compose",
    )

    result = executor.execute(
        ToolCall(
            id="service-1",
            name="start_project_service",
            arguments={"service": "app"},
        ),
        context,
    )

    assert result.success
    assert "super-secret-value" not in result.content
    assert [
        item["service"]
        for item in json.loads(result.content)["services"]
    ] == ["db", "migrate", "app"]
    assert [call[2].name for call in runner.calls] == [
        "db",
        "migrate",
        "app",
    ]
    assert [wait[1] for wait in runner.health_waits] == ["db"]
    assert [wait[1] for wait in runner.completed_waits] == ["migrate"]
    assert runner.calls[-1][2].environment == {
        "API_KEY": "super-secret-value"
    }
    approval = approvals.get_by_execution(result.execution_id)
    assert approval is not None
    assert approval.status is ApprovalStatus.CONSUMED


def test_compose_content_change_after_approval_cancels_execution(
    tmp_path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    compose_path = workspace / "compose.yaml"
    compose_path.write_text(
        f"""
services:
  app:
    image: {IMAGE}
    command: [sleep, "30"]
""",
        encoding="utf-8",
    )
    guard = ResourceGuard((workspace,))
    registry = ToolRegistry()
    runner = FakeRunner()
    register_compose_tools(
        registry,
        runner=runner,
        enable_start=True,
    )
    executions = InMemoryExecutionRepository()
    approvals = InMemoryApprovalRepository()
    executor = ToolExecutor(
        registry=registry,
        security_manager=SecurityManager(
            SecurityPolicy(
                allowed_roots=(workspace,),
                allow_read=True,
                allow_command=True,
                require_command_approval=True,
            ),
            guard,
        ),
        audit_sink=InMemoryAuditSink(),
        execution_repository=executions,
        approval_repository=approvals,
        approval_manager=MutatingApprovalManager(compose_path),
    )
    context = ToolContext(
        workspace_root=workspace,
        resource_guard=guard,
        task_id="task-compose",
    )

    result = executor.execute(
        ToolCall(
            id="service-race",
            name="start_project_service",
            arguments={"service": "app"},
        ),
        context,
    )

    assert not result.success
    assert result.error_code == "resource_changed"
    assert runner.calls == []
    execution = executions.get(result.execution_id)
    assert execution is not None
    assert execution.status is ExecutionStatus.CANCELLED
    approval = approvals.get_by_execution(result.execution_id)
    assert approval is not None
    assert approval.status is ApprovalStatus.EXPIRED
