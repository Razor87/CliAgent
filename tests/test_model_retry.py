from __future__ import annotations

import pytest

from agent.core.model_retry import ModelRetryPolicy
from agent.domain.response import ModelCallError, ModelCallErrorCategory


def _error(
    category: ModelCallErrorCategory,
    *,
    retryable: bool = True,
    retry_after: float | None = None,
) -> ModelCallError:
    return ModelCallError(
        category=category,
        message="test",
        retryable=retryable,
        retry_after=retry_after,
    )


@pytest.mark.parametrize(
    "category",
    [
        ModelCallErrorCategory.RATE_LIMIT,
        ModelCallErrorCategory.SERVER,
    ],
)
def test_policy_retries_safe_transient_categories(
    category: ModelCallErrorCategory,
) -> None:
    policy = ModelRetryPolicy(max_attempts=2)

    assert policy.should_retry(
        _error(category),
        emitted_output=False,
    )


def test_policy_blocks_unsafe_or_partial_retries() -> None:
    policy = ModelRetryPolicy(max_attempts=2)

    assert not policy.should_retry(
        _error(ModelCallErrorCategory.AUTH),
        emitted_output=False,
    )
    assert not policy.should_retry(
        _error(ModelCallErrorCategory.RATE_LIMIT),
        emitted_output=True,
    )
    assert not policy.should_retry(
        _error(ModelCallErrorCategory.TRANSPORT),
        emitted_output=False,
    )


def test_transport_retry_requires_explicit_opt_in() -> None:
    policy = ModelRetryPolicy(retry_transport=True)

    assert policy.should_retry(
        _error(ModelCallErrorCategory.TRANSPORT),
        emitted_output=False,
    )


def test_policy_honors_retry_after_and_caps_delay() -> None:
    policy = ModelRetryPolicy(
        base_delay_seconds=0.5,
        max_delay_seconds=2.0,
    )

    assert policy.delay_for(
        _error(
            ModelCallErrorCategory.RATE_LIMIT,
            retry_after=0.25,
        ),
        failed_attempt=0,
    ) == 0.25
    assert policy.delay_for(
        _error(ModelCallErrorCategory.RATE_LIMIT),
        failed_attempt=2,
    ) == 2.0
    assert policy.delay_for(
        _error(
            ModelCallErrorCategory.RATE_LIMIT,
            retry_after=30,
        ),
        failed_attempt=0,
    ) == 2.0
