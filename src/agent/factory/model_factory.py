"""根据模型配置 ID 和当前环境变量创建模型适配器。

工厂集中处理密钥解析、模型/URL 环境变量覆盖和协议分派，确保调用方
不会直接构造供应商客户端，也不会把 API Key 写入配置对象或日志。
"""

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
    """模型配置到 ModelAdapter 的构造器，可通过 client_factory 注入测试桩。"""

    def __init__(
        self,
        configs: Mapping[str, ModelConfig],
        *,
        env: Mapping[str, str] | None = None,
        client_factory: ClientFactory | None = None,
    ) -> None:
        """保存不可变配置映射、环境变量来源和 OpenAI 客户端工厂。"""
        self.configs = dict(configs)
        self.env = os.environ if env is None else env
        self.client_factory = client_factory or OpenAI

    def create(self, config_id: str) -> ModelAdapter:
        """创建指定配置 ID 的模型适配器。

        缺少配置、API Key、协议支持时立即抛出 ConfigurationError，避免
        延迟到第一次模型调用才发现部署错误。
        """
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

        # max_retries=0 是有意设置：重试由 AgentLoop/ModelRetryPolicy 统一控制，
        # 防止 SDK 隐式重试导致工具调用请求被重复提交。
        client = self.client_factory(
            api_key=api_key,
            base_url=resolved.base_url,
            timeout=resolved.request_timeout_seconds,
            max_retries=0,
        )
        return OpenAICompatibleAdapter(resolved, client)

    def _resolve_model_name(self, config: ModelConfig) -> str:
        """优先使用环境变量覆盖，否则使用模型配置文件中的值。"""
        if config.model_env:
            override = self.env.get(config.model_env)
            if override:
                return override
        return config.model

    def _resolve_base_url(self, config: ModelConfig) -> str | None:
        """解析可选的供应商 Base URL 覆盖值。"""
        if config.base_url_env:
            override = self.env.get(config.base_url_env)
            if override:
                return override
        return config.base_url
