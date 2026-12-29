from __future__ import annotations

import os
from dataclasses import replace
from typing import Callable, Mapping

from openai import OpenAI

from agent.adapters.base import ModelAdapter
from agent.adapters.openai_compatible import OpenAICompatibleAdapter
from agent.domain.model_config import ModelConfig, ModelProtocol
from agent.utils.exceptions import ConfigurationError

ClientFactory = Callable[..., object]


class ModelFactory:
    def __init__(
        self,
        configs: Mapping[str, ModelConfig],
        *,
        env: Mapping[str, str] | None = None,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self.configs = dict(configs)
        self.env = os.environ if env is None else env
        self.client_factory = client_factory or OpenAI

    def create(self, config_id: str) -> ModelAdapter:
        try:
            config = self.configs[config_id]
        except KeyError as exc:
            raise ConfigurationError(f"未知模型配置: {config_id}") from exc

        api_key = self.env.get(config.api_key_env)
        if not api_key:
            raise ConfigurationError(
                f"模型 {config_id!r} 缺少环境变量 {config.api_key_env}"
            )

        resolved = replace(
            config,
            model=self._resolve_model_name(config),
            base_url=self._resolve_base_url(config),
        )
        if resolved.protocol is not ModelProtocol.OPENAI_COMPATIBLE:
            raise ConfigurationError(
                f"不支持的模型协议: {resolved.protocol.value}"
            )

        client = self.client_factory(
            api_key=api_key,
            base_url=resolved.base_url,
            timeout=resolved.request_timeout_seconds,
            max_retries=0,
        )
        return OpenAICompatibleAdapter(resolved, client)

    def _resolve_model_name(self, config: ModelConfig) -> str:
        if config.model_env:
            override = self.env.get(config.model_env)
            if override:
                return override
        return config.model

    def _resolve_base_url(self, config: ModelConfig) -> str | None:
        if config.base_url_env:
            override = self.env.get(config.base_url_env)
            if override:
                return override
        return config.base_url
