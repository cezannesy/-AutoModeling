from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass

from ..database import db


@dataclass(frozen=True)
class ResourceLimits:
    profile: str
    memory_gb: float
    agent_concurrency: int
    local_process_concurrency: int
    process_memory_mb: int


def physical_memory_gb() -> float:
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_ulong),
                ("memory_load", ctypes.c_ulong),
                ("total_physical", ctypes.c_ulonglong),
                ("available_physical", ctypes.c_ulonglong),
                ("total_page_file", ctypes.c_ulonglong),
                ("available_page_file", ctypes.c_ulonglong),
                ("total_virtual", ctypes.c_ulonglong),
                ("available_virtual", ctypes.c_ulonglong),
                ("available_extended_virtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return round(status.total_physical / (1024**3), 2)
    try:
        return round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024**3), 2)
    except (AttributeError, OSError, ValueError):
        return 8.0


def resource_limits() -> ResourceLimits:
    row = db.one("SELECT value FROM settings WHERE key='resource_profile'")
    configured = str(row["value"] if row else "auto")
    memory = physical_memory_gb()
    effective = configured
    if effective == "auto":
        effective = "performance_16gb" if memory >= 15.0 else "compat_8gb"
    if effective == "performance_16gb":
        return ResourceLimits(effective, memory, 4, 2, 4096)
    return ResourceLimits("compat_8gb", memory, 2, 1, 2048)
