"""Main process of one consumer's service: lock, one owner, then a proven end.

Run it only as ``bloodbank-ephemeral-<consumer>.service`` (see README). It takes
the owner lock, starts one ingress-plus-executor process that inherits it, and
keeps the lock until that process and all its descendants are gone. If this
process dies first, systemd kills the cgroup before it can start a replacement.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys

import containment
import ownership

LOCK_DIRECTORY = "BB_EPHEMERAL_LOCK_DIRECTORY"
LOCK_FD = "BB_EPHEMERAL_LOCK_FD"


def supervise(consumer: str, directory: str, argv: list[str]) -> int:
    if not argv:
        raise ownership.OwnershipError("owner command required")
    stops = {signal.SIGTERM, signal.SIGINT}
    # Hold back a stop that arrives before there is an owner to pass it to.
    signal.pthread_sigmask(signal.SIG_BLOCK, stops)
    fence = containment.Fence(consumer)
    lock = ownership.OwnerLock(directory, consumer)
    child = None
    try:
        env = dict(os.environ, **{LOCK_DIRECTORY: str(directory), LOCK_FD: str(lock.fd)})
        child = lock.spawn(argv, env=env, stdin=subprocess.DEVNULL, start_new_session=True)
        for number in stops:
            signal.signal(number, lambda _number, _frame: child.terminate())
        signal.pthread_sigmask(signal.SIG_UNBLOCK, stops)
        code = child.wait()
    finally:
        signal.pthread_sigmask(signal.SIG_BLOCK, stops)
        # On failure this raises with the lock still held: the exit that follows
        # makes systemd kill the cgroup.
        fence.clear()
        lock.release()
    return code if code >= 0 else 128 - code


def adopt(consumer: str) -> tuple[ownership.OwnerLock, containment.Fence]:
    """In the owner, before it starts anything: check the fence, take the lock."""
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT})
    try:
        directory, fd = os.environ[LOCK_DIRECTORY], int(os.environ[LOCK_FD])
    except (KeyError, ValueError):
        raise ownership.OwnershipError("not started by the supervisor") from None
    fence = containment.Fence(consumer)
    return ownership.OwnerLock(directory, consumer, inherited_fd=fd), fence


if __name__ == "__main__":
    if len(sys.argv) < 5 or sys.argv[3] != "--":
        print("usage: supervisor.py CONSUMER LOCK_DIRECTORY -- OWNER_COMMAND...", file=sys.stderr)
        raise SystemExit(2)
    try:
        raise SystemExit(supervise(sys.argv[1], sys.argv[2], sys.argv[4:]))
    except (ownership.OwnershipError, containment.ContainmentError) as error:
        print(f"ephemeral ingress refused: {error}", file=sys.stderr)
        raise SystemExit(75)
