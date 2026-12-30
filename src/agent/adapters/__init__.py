"""模型适配层公开接口。"""

from .base import DeltaCallback, ModelAdapter, normalize_finish_reason
from .openai_compatible import OpenAICompatibleAdapter

__all__ = [
    "DeltaCallback",
    "ModelAdapter",
    "OpenAICompatibleAdapter",
    "normalize_finish_reason",
]
