from __future__ import annotations

import asyncio
import ctypes
import os

import pytest

from amodeling.services.parent_watchdog import (
    _windows_process_api,
    configured_parent_pid,
    parent_process_alive,
    watch_parent_process,
)


def test_watchdog_rejects_self_reference_and_invalid_pid() -> None:
    assert parent_process_alive(os.getpid()) is False
    assert parent_process_alive(-1) is False


def test_configured_parent_pid_rejects_invalid_values(monkeypatch) -> None:
    monkeypatch.setenv("MAS_PARENT_PID", "not-a-pid")
    assert configured_parent_pid() is None
    monkeypatch.setenv("MAS_PARENT_PID", "123")
    assert configured_parent_pid() == 123


def test_watchdog_requests_exit_when_parent_is_missing(monkeypatch) -> None:
    monkeypatch.setattr("amodeling.services.parent_watchdog.parent_process_alive", lambda _pid: False)
    exits: list[int] = []
    asyncio.run(watch_parent_process(987654, interval=0, exit_process=exits.append))
    assert exits == [0]


@pytest.mark.skipif(os.name != "nt", reason="Win32 ctypes contract")
def test_windows_process_api_uses_pointer_sized_handle() -> None:
    from ctypes import wintypes

    open_process, get_exit_code_process, close_handle = _windows_process_api()

    assert open_process.restype is wintypes.HANDLE
    assert open_process.argtypes == [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    assert get_exit_code_process.restype is wintypes.BOOL
    assert get_exit_code_process.argtypes == [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    assert close_handle.restype is wintypes.BOOL
    assert close_handle.argtypes == [wintypes.HANDLE]
