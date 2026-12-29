from dataclasses import replace

import pytest

from agent.config.config_loader import DEFAULT_CONFIG_DIR, load_app_config
from agent.domain.common import Capability
from agent.factory.model_factory import ModelFactory
from agent.utils.exceptions import ConfigurationError, UnsupportedCapabilityError


class DummyClient:
    pass


def test_factory_resolves_env_overrides_and_creates_adapter() -> None:
    config = load_app_config(DEFAULT_CONFIG_DIR).models["deepseek_flash"]
    calls = []

    def client_factory(**kwargs):
        calls.append(kwargs)
        return DummyClient()

    factory = ModelFactory(
        {"deepseek_flash": config},
        env={
            "DEEPSEEK_API_KEY": "test-secret",
            "DEEPSEEK_BASE_URL": "https://example.test/v1",
            "DEEPSEEK_MODEL": "override-model",
        },
        client_factory=client_factory,
    )
    adapter = factory.create("deepseek_flash")

    assert adapter.config.model == "override-model"
    assert adapter.config.base_url == "https://example.test/v1"
    assert calls[0]["api_key"] == "test-secret"
    assert calls[0]["max_retries"] == 0


def test_factory_rejects_missing_api_key() -> None:
    config = load_app_config(DEFAULT_CONFIG_DIR).models["deepseek_flash"]
    factory = ModelFactory({"deepseek_flash": config}, env={})
    with pytest.raises(ConfigurationError, match="DEEPSEEK_API_KEY"):
        factory.create("deepseek_flash")


def test_factory_rejects_capability_not_supported_by_adapter() -> None:
    config = replace(
        load_app_config(DEFAULT_CONFIG_DIR).models["deepseek_flash"],
        configured_capabilities=frozenset({Capability.VISION}),
    )
    factory = ModelFactory(
        {"deepseek_flash": config},
        env={"DEEPSEEK_API_KEY": "test-secret"},
        client_factory=lambda **_: DummyClient(),
    )
    with pytest.raises(UnsupportedCapabilityError, match="vision"):
        factory.create("deepseek_flash")
