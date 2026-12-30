"""设置当前进程和当前线程的显示名称。

这层只改变 `ps`、`top`、`htop` 或调试器中看到的名字，不影响任务调度、
权限或安全边界。设置失败时必须保持无副作用，不能因为外观名称导致
Agent 无法启动。

优先使用 `setproctitle` 改写完整进程标题；没有该扩展时，在 Linux 使用
`prctl(PR_SET_NAME)`、macOS 使用 `pthread_setname_np`、Windows 使用
`SetThreadDescription` 作为尽力而为的降级方案。
"""

from __future__ import annotations

import ctypes
import sys
import threading

PROCESS_NAME = "razor-agent"

_LINUX_TASK_NAME_MAX_BYTES = 15
_MACOS_THREAD_NAME_MAX_BYTES = 63
_WINDOWS_THREAD_NAME_MAX_CHARS = 255


def set_process_identity(title: str = PROCESS_NAME) -> tuple[bool, bool]:
    """同时设置进程标题和当前线程名。

    返回 `(进程标题是否设置成功, 线程名是否设置成功)`，调用方可以忽略
    返回值，因为该功能只影响进程展示，不影响 Agent 正确性。
    """
    return set_process_title(title), set_thread_name(title)


def set_process_title(title: str = PROCESS_NAME) -> bool:
    """设置 `ps/top/htop` 中显示的进程标题。

    首选 `setproctitle`，它能在 macOS、Linux 和 BSD 上改写进程命令行；
    扩展缺失或设置失败时退回当前平台的内核名称接口。
    """
    normalized = _normalize_name(title)
    if normalized is None:
        return False
    if _set_with_setproctitle(normalized):
        return True
    return _set_os_current_task_name(normalized)


def set_thread_name(title: str = PROCESS_NAME) -> bool:
    """设置 Python 当前线程名和当前平台的内核线程名。"""
    normalized = _normalize_name(title)
    if normalized is None:
        return False
    threading.current_thread().name = normalized
    return _set_os_current_task_name(normalized)


def _normalize_name(title: str) -> str | None:
    """去掉首尾空白；空名称不设置，避免清空进程显示信息。"""
    normalized = title.strip()
    return normalized or None


def _set_with_setproctitle(title: str) -> bool:
    """尽力调用可选依赖 `setproctitle`，并吞掉所有平台外观错误。"""
    try:
        import setproctitle
    except (ImportError, OSError):
        return False
    try:
        setproctitle.setproctitle(title)
    except Exception:
        return False
    return True


def _set_os_current_task_name(title: str) -> bool:
    """调用当前平台的内核接口设置当前线程/进程名。

    Linux 的 PR_SET_NAME 长度为 15 字节；macOS pthread_setname_np 只影响
    内核线程名；Windows 使用 SetThreadDescription。任何失败都返回 False。
    """
    try:
        if sys.platform.startswith("linux"):
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            name = _truncate_utf8(title, _LINUX_TASK_NAME_MAX_BYTES)
            return libc.prctl(15, ctypes.c_char_p(name), 0, 0, 0) == 0
        if sys.platform == "darwin":
            libc = ctypes.CDLL("libc.dylib", use_errno=True)
            name = _truncate_utf8(title, _MACOS_THREAD_NAME_MAX_BYTES)
            return libc.pthread_setname_np(ctypes.c_char_p(name)) == 0
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentThread.restype = ctypes.c_void_p
            kernel32.SetThreadDescription.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
            ]
            kernel32.SetThreadDescription.restype = ctypes.c_long
            name = title[:_WINDOWS_THREAD_NAME_MAX_CHARS]
            handle = kernel32.GetCurrentThread()
            return kernel32.SetThreadDescription(handle, name) >= 0
    except (AttributeError, OSError, ValueError):
        return False
    return False


def _truncate_utf8(value: str, max_bytes: int) -> bytes:
    """按字节上限截断 UTF-8，且不留下半个多字节字符。"""
    if max_bytes <= 0:
        return b""
    raw = value.encode("utf-8")
    if len(raw) <= max_bytes:
        return raw
    return raw[:max_bytes].decode("utf-8", errors="ignore").encode("utf-8")
