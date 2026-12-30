"""执行期间 stdout/stderr 的硬字节上限收集器。

该层只控制内存占用，不做 Token 预算或秘密脱敏；后者分别由 ContextManager
和 OutputGuard 负责。达到上限后停止追加并保留 truncated 标记。
"""

from __future__ import annotations


class OutputCollector:
    """累计 stdout/stderr 并限制合并后的总字节数。"""

    def __init__(self, max_bytes: int) -> None:
        """初始化空缓冲和上限。"""
        self.max_bytes = max_bytes
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.truncated = False

    @property
    def total_bytes(self) -> int:
        """当前已收集的 stdout 与 stderr 总字节数。"""
        return len(self.stdout) + len(self.stderr)

    def add_stdout(self, data: bytes) -> bool:
        """追加标准输出；缓冲区已满时返回 False 并标记截断。"""
        return self._add(self.stdout, data)

    def add_stderr(self, data: bytes) -> bool:
        """追加标准错误；与 stdout 共享同一个总字节上限。"""
        return self._add(self.stderr, data)

    def _add(self, target: bytearray, data: bytes) -> bool:
        """写入尽可能多的前缀，并返回本次数据是否被完整接收。"""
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
