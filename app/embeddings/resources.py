"""Check Windows memory headroom before reading large documents."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

GIB = 1024**3


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.DWORD),
        ("load", wintypes.DWORD),
        ("total_physical", ctypes.c_uint64),
        ("available_physical", ctypes.c_uint64),
        ("total_commit", ctypes.c_uint64),
        ("available_commit", ctypes.c_uint64),
        ("total_virtual", ctypes.c_uint64),
        ("available_virtual", ctypes.c_uint64),
        ("available_extended_virtual", ctypes.c_uint64),
    ]


def check_windows_memory(required: int) -> None:
    if sys.platform != "win32":
        return
    status = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise ctypes.WinError()
    if min(status.available_physical, status.available_commit) < required:
        raise RuntimeError(
            f"Need {required / GIB:.1f} GiB each of available RAM and commit headroom. "
            f"Windows reports {status.available_physical / GIB:.1f} GiB RAM and "
            f"{status.available_commit / GIB:.1f} GiB commit headroom."
        )
