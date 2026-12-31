"""Single-owner lock and the leases that every owned step runs under.

The advisory ``flock`` excludes a second owner on this host. It says nothing
about a previous owner's surviving processes: ``containment`` proves that.

Every step that depends on being the owner (store, journal, action, response,
acknowledgement) runs inside ``lease()``. Two rules make ownership changes safe:

* once ownership is revoked no lease can start and ``Lease.check`` refuses;
* ``release()`` drops the lock only after every lease has ended.

Ownership therefore ends at ``release()``, not at ``revoke()``. A step that passed
its check just before a revocation still completes as the exclusive owner: the
lock is held, and no replacement can prove its fence while this process lives.
That holds even if the lock file was replaced underneath it.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import threading

import wire


class OwnershipError(RuntimeError):
    pass


class OwnershipLost(OwnershipError):
    """This process is no longer, or not yet, the owner."""


class Lease:
    def __init__(self, owner):
        self._owner = owner

    def check(self) -> None:
        if not self._owner.valid():
            raise OwnershipLost("ownership lost")


class OwnerLock:
    def __init__(self, directory: str | Path, consumer: str, *, inherited_fd: int | None = None):
        """Take the lock, or adopt the open file description a supervisor holds."""
        if not wire.token(consumer):
            raise OwnershipError("invalid consumer")
        path = Path(directory)
        if not path.is_absolute():
            raise OwnershipError("lock directory must be absolute")
        self._state = threading.Condition()
        self._leases = 0
        self._revoked = False
        self.consumer = consumer
        self.name = consumer + ".lock"
        self.fd = -1 if inherited_fd is None else inherited_fd
        self.dirfd = -1
        try:
            self.dirfd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            info = os.fstat(self.dirfd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise OwnershipError("unprotected lock directory")
            if inherited_fd is None:
                self.fd = os.open(self.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self.dirfd)
            else:
                os.set_inheritable(self.fd, False)
            held = os.fstat(self.fd)
            if not stat.S_ISREG(held.st_mode) or held.st_uid != os.geteuid() or held.st_mode & 0o077 or held.st_nlink != 1:
                raise OwnershipError("unprotected lock file")
            try:
                # A no-op on an inherited description that already holds it, a
                # refusal on any other description while somebody else does.
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise OwnershipError("owner already active") from None
            if not self._path_intact():
                raise OwnershipError("lock path changed")
        except BaseException as error:
            self._close()
            if isinstance(error, OSError):
                raise OwnershipError("lock unavailable") from None
            raise

    def _path_intact(self) -> bool:
        if self.fd < 0:
            return False
        try:
            held = os.fstat(self.fd)
            current = os.stat(self.name, dir_fd=self.dirfd, follow_symlinks=False)
            return held.st_nlink == 1 and (held.st_dev, held.st_ino) == (current.st_dev, current.st_ino)
        except OSError:
            return False

    def valid(self) -> bool:
        with self._state:
            if not self._revoked and not self._path_intact():
                self._revoked = True  # latched: a restored path does not restore ownership
            return not self._revoked

    @contextlib.contextmanager
    def lease(self):
        """Hold the lock for one owned unit of work; usable across ``await``."""
        with self._state:
            if self._revoked or not self._path_intact():
                self._revoked = True
                raise OwnershipLost("ownership lost")
            self._leases += 1
        try:
            yield Lease(self)
        finally:
            with self._state:
                self._leases -= 1
                self._state.notify_all()

    def spawn(self, argv: list[str], **kwargs) -> subprocess.Popen:
        """Start an action child that inherits the locked file description."""
        if "pass_fds" in kwargs or "preexec_fn" in kwargs:
            raise OwnershipError("unsupported child options")
        with self.lease():
            return subprocess.Popen(argv, pass_fds=(self.fd,), **kwargs)

    def revoke(self) -> None:
        """Stop owning now. Never blocks and never drops the lock."""
        with self._state:
            self._revoked = True

    def release(self, timeout: float | None = None) -> bool:
        """Revoke, wait for every lease, then drop the lock; False keeps it held."""
        self.revoke()
        with self._state:
            if not self._state.wait_for(lambda: self._leases == 0, timeout):
                return False
            self._close()
            return True

    def _close(self) -> None:
        # Never issue LOCK_UN: surviving inheritors must retain exclusion.
        self._revoked = True
        for name in ("fd", "dirfd"):
            value = getattr(self, name)
            if value >= 0:
                os.close(value)
                setattr(self, name, -1)
