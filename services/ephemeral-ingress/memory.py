"""Linux-only process memory protection; call in a dedicated service child."""
from __future__ import annotations

import ctypes
import os
import resource
import sys

_protected_pid = None


class MemoryProtectionError(RuntimeError):
    pass


def protect() -> None:
    """Disable dumps and lock current and future pages, failing closed.

    This changes only the calling process. It does not guarantee physical
    zeroization of immutable objects or memory copied into other processes.
    """
    global _protected_pid
    _protected_pid = None
    if not sys.platform.startswith("linux"):
        raise MemoryProtectionError("memory protection unavailable")
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
            raise MemoryProtectionError("memory protection unavailable")
        if libc.mlockall(1 | 2) != 0:  # MCL_CURRENT | MCL_FUTURE
            raise MemoryProtectionError("memory protection unavailable")
        if resource.getrlimit(resource.RLIMIT_CORE) != (0, 0) or libc.prctl(3, 0, 0, 0, 0) != 0:
            raise MemoryProtectionError("memory protection unavailable")
    except (OSError, ValueError):
        raise MemoryProtectionError("memory protection unavailable") from None
    _protected_pid = os.getpid()


def protected() -> bool:
    return _protected_pid == os.getpid()
