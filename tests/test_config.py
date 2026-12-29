from pathlib import Path

import pytest

from agent.config.config_loader import (
    DEFAULT_CONFIG_DIR,
    load_app_config,
    load_models,
    load_sandbox,
    load_settings,
    parse_model_config,
)
from agent.domain.common import Capability
from agent.domain.response import FinishReason
from agent.utils.exceptions import ConfigurationError


def test_repository_configuration_loads() -> None:
    app = load_app_config(DEFAULT_CONFIG_DIR)

    assert app.settings.default_model == "deepseek_flash"
    assert app.settings.task_timeout_seconds == 1800
    assert app.settings.execution_lease_seconds == 900
    assert app.settings.model_retry.max_attempts == 2
    assert app.settings.model_retry.base_delay_seconds == 0.5
    assert app.settings.model_retry.retry_transport is False
    assert app.security.default_effect == "deny"
    assert app.security.allowed_roots
    assert app.security.allow_read is True
    assert app.security.allow_write is False
    assert app.security.require_delete_approval is True
    assert app.security.allow_command is False
    assert app.security.allow_workspace_write is False
    assert app.security.allow_network is False
    assert app.security.require_command_approval is True
    assert app.security.approval_expire_after_seconds == 300
    assert app.sandbox.enabled is False
    assert app.sandbox.network_enabled is False
    assert app.sandbox.network_name == "agent-egress-internal"
    assert app.sandbox.proxy_url == "http://agent-proxy:8080"
    assert app.sandbox.managed_proxy_enabled is False
    assert app.sandbox.max_active_sessions == 4
    assert app.sandbox.idle_timeout_seconds == 1800
    assert app.sandbox.image is None
    assert app.sandbox.build.enabled is False
    assert app.sandbox.build.dockerfile == "Dockerfile"
    assert app.skills.builtin_dir.name == "skills"
    assert app.skills.auto_select is True
    assert app.skills.trust_user_scripts is False
    model = app.models["deepseek_flash"]
    assert model.protocol.value == "openai_compatible"
    assert Capability.TOOL_CALLING in model.configured_capabilities
    assert model.provider_profile is not None
    assert (
        model.provider_profile.finish_reason_map["insufficient_system_resource"]
        is FinishReason.RESOURCE_EXHAUSTED
    )
    assert model.tokenizer is not None
    assert model.tokenizer.id == "deepseek_v4"


def test_invalid_model_config_is_rejected() -> None:
    with pytest.raises(ConfigurationError, match="max_output_tokens"):
        parse_model_config(
            "broken",
            {
                "provider": "test",
                "protocol": "openai_compatible",
                "model": "test-model",
                "api_key_env": "TEST_API_KEY",
                "context_window": 1024,
                "max_output_tokens": 2048,
                "provider_profile": {
                    "version": "1",
                    "api_surface": "chat_completions",
                    "finish_reason_map": {"stop": "stop"},
                    "reasoning_history": {"mode": "optional"},
                },
            },
        )


def test_unknown_finish_reason_mapping_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "models.yaml"
    path.write_text(
        """
models:
  broken:
    provider: test
    protocol: openai_compatible
    model: test
    api_key_env: TEST_KEY
    context_window: 4096
    max_output_tokens: 512
    provider_profile:
      version: "1"
      api_surface: chat_completions
      finish_reason_map:
        stop: made_up_reason
      reasoning_history:
        mode: optional
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError, match="FinishReason"):
        load_models(path)


def test_model_retry_settings_are_validated(tmp_path: Path) -> None:
    path = tmp_path / "settings.yaml"
    path.write_text(
        """
default_model: test
model_retry:
  max_attempts: 0
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError, match="max_attempts"):
        load_settings(path)


def test_log_level_setting_is_validated(tmp_path: Path) -> None:
    path = tmp_path / "settings.yaml"
    path.write_text(
        """
default_model: test
log_level: verbose
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError, match="log_level"):
        load_settings(path)


def test_managed_proxy_configuration_is_validated(tmp_path: Path) -> None:
    path = tmp_path / "sandbox.yaml"
    path.write_text(
        """
sandbox:
  enabled: true
  backend: docker
  image: alpine@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  network:
    enabled: true
    docker_network: agent-internal
    proxy_url: http://managed-proxy:8080
    managed_proxy:
      enabled: true
      image: proxy@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
      external_network: agent-external
      container_name: managed-proxy
      command: [serve]
      allowed_domains: [example.com]
      listen_port: 8080
""",
        encoding="utf-8",
    )

    settings = load_sandbox(path)

    assert settings.managed_proxy_enabled is True
    assert settings.managed_proxy_command == ("serve",)
    assert settings.managed_proxy_allowed_domains == ("example.com",)

    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "proxy_url: http://managed-proxy:8080",
            "proxy_url: http://wrong-host:8080",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="proxy_url"):
        load_sandbox(path)


def test_builtin_managed_proxy_uses_fixed_command(tmp_path: Path) -> None:
    image = (
        "python@sha256:"
        + "a" * 64
    )
    base = f"""
sandbox:
  enabled: true
  backend: docker
  image: {image}
  network:
    enabled: true
    docker_network: agent-internal
    proxy_url: http://agent-proxy:8080
    managed_proxy:
      enabled: true
      implementation: builtin
      image: {image}
      external_network: agent-external
      container_name: agent-proxy
      allowed_domains: [example.com]
      listen_port: 8080
"""
    path = tmp_path / "sandbox.yaml"
    path.write_text(base, encoding="utf-8")

    settings = load_sandbox(path)
    assert settings.managed_proxy_implementation == "builtin"
    assert settings.managed_proxy_command == ()

    path.write_text(
        base
        + "      command: [custom-proxy]\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="builtin proxy"):
        load_sandbox(path)
