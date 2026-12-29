from __future__ import annotations


class OutputCollector:
    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.truncated = False

    @property
    def total_bytes(self) -> int:
        return len(self.stdout) + len(self.stderr)

    def add_stdout(self, data: bytes) -> bool:
        return self._add(self.stdout, data)

    def add_stderr(self, data: bytes) -> bool:
        return self._add(self.stderr, data)

    def _add(self, target: bytearray, data: bytes) -> bool:
        remaining = self.max_bytes - self.total_bytes
        if remaining <= 0:
            self.truncated = True
            return False
        if len(data) > remaining:
            target.extend(data[:remaining])
            self.truncated = True
            return False
        target.extend(data)
        return True
