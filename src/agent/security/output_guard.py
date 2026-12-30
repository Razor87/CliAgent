"""工具输出进入模型上下文前的敏感信息过滤和长度保护。

OutputCollector 控制执行期间收集的原始字节；OutputGuard 控制模型可见
文本，二者职责不同。这里的规则覆盖常见私钥、Bearer Token、API Key 和
密码字段，截断前先脱敏，避免秘密完整或部分进入模型请求。
"""

from __future__ import annotations

import re
from dataclasses import dataclass


_TRUNCATION_BOUNDARY = (
    r"(?=$|\n\.\.\.\[(?:file|output) truncated(?:[^\]]*)\])"
)

_SECRET_PATTERNS = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
        r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
        re.DOTALL,
    ),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]*"
        + _TRUNCATION_BOUNDARY
    ),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(
        r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]*"
        + _TRUNCATION_BOUNDARY
    ),
    re.compile(
        r"(?i)((?:api[_-]?key|access[_-]?token|secret|password)\s*[:=]\s*)"
        r"([^\s,;\"'}\]]+)"
    ),
)


@dataclass(frozen=True, slots=True)
class OutputGuard:
    """对工具返回文本执行脱敏和最大字符数限制。"""

    max_chars: int = 20_000

    def sanitize(self, text: str) -> str:
        """脱敏常见凭据并按 max_chars 截断。"""
        sanitized = text
        for pattern in _SECRET_PATTERNS:
            # 保留键名/前缀，只替换真正的秘密值，便于阅读日志和工具结果。
            if pattern.groups == 2:
                sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
            elif pattern.groups == 1:
                sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
            else:
                sanitized = pattern.sub("[REDACTED]", sanitized)
        if len(sanitized) <= self.max_chars:
            return sanitized
        # 截断发生在脱敏之后，避免把一个秘密切成两半后漏检。
        marker = "\n...[truncated]"
        keep = max(0, self.max_chars - len(marker))
        return sanitized[:keep] + marker
