"""Linux-only process memory protection; call in a dedicated service child."""
from __future__ import annotations

import ctypes
import os
import resource
import sys

_protected_pid = None


class MemoryProtectionError(RuntimeError):
    pass


def refuse_dumps() -> None:
    """Keep this process out of core dumps and other processes' reach.

    Its children keep only the limit. One byte refuses a dump to a file and a dump
    to a crash handler such as apport; zero would let the handler have it.
    """
    try:
        limit = 1 if resource.getrlimit(resource.RLIMIT_CORE)[1] else 0
        resource.setrlimit(resource.RLIMIT_CORE, (limit, limit))
        if sys.platform.startswith("linux"):
            libc = ctypes.CDLL(None, use_errno=True)
            # PR_SET_DUMPABLE, then PR_GET_DUMPABLE
            if libc.prctl(4, 0, 0, 0, 0) != 0 or libc.prctl(3, 0, 0, 0, 0) != 0:
                raise MemoryProtectionError("memory protection unavailable")
        if resource.getrlimit(resource.RLIMIT_CORE) != (limit, limit):
            raise MemoryProtectionError("memory protection unavailable")
    except (OSError, ValueError):
        raise MemoryProtectionError("memory protection unavailable") from None


def protect() -> None:
    """Disable dumps and lock current and future pages, failing closed.

    This changes only the calling process. It does not guarantee physical
    zeroization of immutable objects or memory copied into other processes.
    """
    global _protected_pid
    _protected_pid = None
    if not sys.platform.startswith("linux"):
        raise MemoryProtectionError("memory protection unavailable")
    refuse_dumps()
    if ctypes.CDLL(None, use_errno=True).mlockall(1 | 2) != 0:  # MCL_CURRENT | MCL_FUTURE
        raise MemoryProtectionError("memory protection unavailable")
    _protected_pid = os.getpid()


def protected() -> bool:
    return _protected_pid == os.getpid()
