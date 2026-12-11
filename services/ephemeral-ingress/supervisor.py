"""Minimal supervised action-child launcher, not a cross-host fencing service."""
from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import threading

import ownership


class Supervisor:
    """Own a local flock and wait for every child started through this API."""
    def __init__(self, directory, consumer, *, previous_fenced):
        if not callable(previous_fenced) or previous_fenced() is not True:
            raise ownership.OwnershipError("previous owner fencing unconfirmed")
        self.lock = ownership.OwnerLock(directory, consumer)
        self.children = set()
        self.guard = threading.Lock()
        self.closed = False

    def valid(self):
        return not self.closed and self.lock.valid()

    def previous_fenced(self):
        return self.valid()

    def spawn(self, argv, **kwargs):
        with self.guard:
            if not self.valid() or not argv or "pass_fds" in kwargs or "preexec_fn" in kwargs:
                raise ownership.OwnershipError("supervisor unavailable")
            wrapper = os.path.abspath(__file__)
            child = self.lock.spawn([sys.executable, wrapper, "--child", str(os.getpid()), *argv], **kwargs)
            self.children.add(child)
            return child

    def wait(self, child, timeout=None):
        result = child.wait(timeout=timeout)
        with self.guard:
            self.children.discard(child)
        return result

    def close(self):
        with self.guard:
            self.closed = True
            children = tuple(self.children)
        for child in children:
            child.wait()
        with self.guard:
            self.children.clear()
            self.lock.close()


def _child(argv):
    if not sys.platform.startswith("linux") or len(argv) < 3:
        os._exit(126)
    expected_parent = int(argv[1])
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != expected_parent:
        os._exit(126)
    os.execvp(argv[2], argv[2:])


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        _child(sys.argv[1:])
    raise SystemExit(126)
