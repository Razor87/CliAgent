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
    max_chars: int = 20_000

    def sanitize(self, text: str) -> str:
        sanitized = text
        for pattern in _SECRET_PATTERNS:
            if pattern.groups == 2:
                sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
            elif pattern.groups == 1:
                sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
            else:
                sanitized = pattern.sub("[REDACTED]", sanitized)
        if len(sanitized) <= self.max_chars:
            return sanitized
        marker = "\n...[truncated]"
        keep = max(0, self.max_chars - len(marker))
        return sanitized[:keep] + marker
