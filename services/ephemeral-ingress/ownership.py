"""Protected advisory lock primitives for a single stable consumer.

A lock is only a local exclusion primitive, not proof of cross-host fencing or
broker exclusivity. The supervisor/deployment must enforce those separately.
"""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import stat
import subprocess

import wire


class OwnershipError(RuntimeError):
    pass


class OwnerLock:
    def __init__(self, directory: str | Path, consumer: str):
        if not wire.token(consumer):
            raise OwnershipError("invalid consumer")
        path = Path(directory)
        if not path.is_absolute():
            raise OwnershipError("lock directory must be absolute")
        self.dirfd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        self.fd = -1
        try:
            info = os.fstat(self.dirfd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise OwnershipError("unprotected lock directory")
            self.name = consumer + ".lock"
            self.fd = os.open(self.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self.dirfd)
            lockstat = os.fstat(self.fd)
            if not stat.S_ISREG(lockstat.st_mode) or lockstat.st_uid != os.geteuid() or lockstat.st_mode & 0o077 or lockstat.st_nlink != 1:
                raise OwnershipError("unprotected lock file")
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise OwnershipError("owner already active") from None
            if not self.valid():
                raise OwnershipError("lock path changed")
        except BaseException:
            self.close()
            raise

    def valid(self) -> bool:
        if self.fd < 0:
            return False
        try:
            held = os.fstat(self.fd)
            current = os.stat(self.name, dir_fd=self.dirfd, follow_symlinks=False)
            return held.st_nlink == 1 and (held.st_dev, held.st_ino) == (current.st_dev, current.st_ino)
        except OSError:
            return False

    def spawn(self, argv: list[str], **kwargs) -> subprocess.Popen:
        """Spawn action child with locked open-file description inherited."""
        if not self.valid() or "pass_fds" in kwargs:
            raise OwnershipError("ownership unavailable")
        return subprocess.Popen(argv, pass_fds=(self.fd,), **kwargs)

    def close(self) -> None:
        # Never issue LOCK_UN: surviving inheritors must retain exclusion.
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        if self.dirfd >= 0:
            os.close(self.dirfd)
            self.dirfd = -1
