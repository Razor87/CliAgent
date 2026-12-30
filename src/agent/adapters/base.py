"""模型适配器的统一接口和终止原因归一化入口。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable

from agent.domain.common import Capability, StreamDelta
from agent.domain.model_config import ModelConfig
from agent.domain.request import ModelRequest
from agent.domain.response import FinishReason, ModelResponse

DeltaCallback = Callable[[StreamDelta], None]


def normalize_finish_reason(
    raw_finish_reason: str | None,
    config: ModelConfig,
    *,
    local_cancelled: bool = False,
) -> FinishReason:
    """把供应商原始结束原因映射为统一枚举。

    本地主动取消优先于供应商返回值；缺少 ProviderProfile 或未登记的值
    一律归为 UNKNOWN，由上层保留 raw_finish_reason 供排障。
    """
    if local_cancelled:
        return FinishReason.CANCELLED_BY_USER
    if raw_finish_reason is None:
        return FinishReason.UNKNOWN
    profile = config.provider_profile
    if profile is None:
        return FinishReason.UNKNOWN
    return profile.finish_reason_map.get(raw_finish_reason, FinishReason.UNKNOWN)


class ModelAdapter(ABC):
    """所有模型供应商适配器的抽象基类。

    Adapter 负责协议转换、流式片段解析、错误分类和终止原因映射，
    不负责重试、工具执行或上下文裁剪。
    """

    def __init__(self, config: ModelConfig) -> None:
        """保存当前模型配置，供具体 Adapter 构造请求和解析响应。"""
        self.config = config

    @property
    @abstractmethod
    def supported_capabilities(self) -> frozenset[Capability]:
        """声明当前 Adapter 实际能处理的能力集合。"""
        raise NotImplementedError

    @abstractmethod
    def complete(
        self,
        request: ModelRequest,
        *,
        on_delta: DeltaCallback | None = None,
        timeout_seconds: float | None = None,
    ) -> ModelResponse:
        """执行一次模型调用，并可选地把流式增量交给 on_delta。"""
        raise NotImplementedError
