from dataclasses import replace

from agent.config.config_loader import DEFAULT_CONFIG_DIR, load_app_config
from agent.context.token_counter import TokenCounter
from agent.domain.common import Message, Role
from agent.domain.model_config import TokenizerConfig
from agent.domain.request import ModelRequest
from agent.domain.response import UsageInfo


def test_real_deepseek_tokenizer_is_loaded() -> None:
    configs = load_app_config(DEFAULT_CONFIG_DIR).models
    counter = TokenCounter(configs)

    count = counter.count_text("deepseek_flash", "Hello, 世界!")

    assert count > 0
    assert counter._backend("deepseek_flash").exact is True


def test_request_budget_includes_output_and_margin() -> None:
    configs = load_app_config(DEFAULT_CONFIG_DIR).models
    counter = TokenCounter(configs)
    request = ModelRequest(
        messages=(Message(role=Role.USER, content="hello"),),
        max_output_tokens=1000,
    )

    budget = counter.estimate_request("deepseek_flash", request)

    assert budget.output_reserve_tokens == 1000
    assert budget.safety_margin_tokens >= 512
    assert budget.total_tokens == (
        budget.estimated_input_tokens
        + budget.output_reserve_tokens
        + budget.safety_margin_tokens
    )
    assert budget.fits


def test_missing_tokenizer_falls_back_to_conservative_estimator() -> None:
    model = replace(
        load_app_config(DEFAULT_CONFIG_DIR).models["deepseek_flash"],
        tokenizer=TokenizerConfig(id="missing_tokenizer"),
    )
    counter = TokenCounter({"missing": model})

    budget = counter.estimate_request(
        "missing",
        ModelRequest(messages=(Message(role=Role.USER, content="hello"),)),
    )

    assert not budget.exact
    assert budget.estimated_input_tokens > 0


def test_usage_calibration_is_isolated_by_model() -> None:
    configs = load_app_config(DEFAULT_CONFIG_DIR).models
    counter = TokenCounter(configs)
    request = ModelRequest(
        messages=(Message(role=Role.USER, content="hello"),)
    )
    before = counter.estimate_request("deepseek_flash", request)

    counter.record_usage(
        "deepseek_flash",
        estimated_input_tokens=before.estimated_input_tokens,
        usage=UsageInfo(prompt_tokens=100, completion_tokens=1, total_tokens=101),
    )
    after = counter.estimate_request("deepseek_flash", request)

    assert after.estimated_input_tokens > before.estimated_input_tokens
