from __future__ import annotations

from agent.domain.execution import CancellationToken, TaskBudget


def test_task_budget_reports_remaining_and_expiry() -> None:
    budget = TaskBudget(deadline_monotonic=100.0)

    assert budget.remaining_seconds(now=90.0) == 10.0
    assert budget.remaining_seconds(now=100.0) == 0.0
    assert budget.is_expired(now=100.0)
    assert not budget.is_expired(now=99.9)


def test_cancellation_token_marks_task_cancelled() -> None:
    token = CancellationToken()
    budget = TaskBudget(deadline_monotonic=100.0, cancellation=token)

    assert not budget.is_cancelled
    token.cancel()
    assert budget.is_cancelled
