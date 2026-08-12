from __future__ import annotations

import asyncio
import ctypes
import os
from collections.abc import Callable
from functools import lru_cache


if os.name == "nt":
    from ctypes import wintypes


@lru_cache(maxsize=1)
def _windows_process_api():
    """Return Win32 process functions with pointer-safe ctypes signatures."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    get_exit_code_process = kernel32.GetExitCodeProcess
    get_exit_code_process.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    get_exit_code_process.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    return open_process, get_exit_code_process, close_handle


def parent_process_alive(pid: int) -> bool:
    """Return whether the desktop process that owns the local API is still alive."""
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        open_process, get_exit_code_process, close_handle = _windows_process_api()
        process = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return False
        try:
            exit_code = wintypes.DWORD()
            if not get_exit_code_process(process, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            close_handle(process)
    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError):
        return False
    return True


async def watch_parent_process(
    pid: int,
    *,
    interval: float = 2.0,
    exit_process: Callable[[int], None] = os._exit,
) -> None:
    """Terminate a packaged API process after its Electron owner disappears."""
    while True:
        await asyncio.sleep(interval)
        if not parent_process_alive(pid):
            exit_process(0)
            return


def configured_parent_pid() -> int | None:
    raw = os.environ.get("MAS_PARENT_PID", "").strip()
    if not raw:
        return None
    try:
        pid = int(raw)
    except ValueError:
        return None
    return pid if pid > 0 else None
