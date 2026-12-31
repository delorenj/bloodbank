"""Proof that a previous owner's process tree is gone, from systemd and cgroup v2.

The stable consumer maps to exactly one ``systemd --user`` service. systemd puts
every descendant of that service in one cgroup, whatever sessions they start or
file descriptors they close, and kills the whole cgroup when the main process
ends. An unprivileged process cannot leave a cgroup by forking. So if this
process is that unit's main process (or its direct child), and nothing else is in
the cgroup, no process of an earlier owner can still act.

Not covered: a process that asks another service manager or daemon to run
something for it. An external effect like that is what ``execution_uncertain``
exists for. Operations take their argv from trusted code, never from a command.

Nothing here needs root, extra privileges or a changed host setting.
"""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import time

import wire

CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROPERTIES = ("Id", "MainPID", "ControlGroup", "KillMode", "SendSIGKILL", "TimeoutStopUSec")


class ContainmentError(RuntimeError):
    pass


def unit_name(consumer: str) -> str:
    if not wire.token(consumer):
        raise ContainmentError("invalid consumer")
    # systemd allows every token character in a unit name.
    return f"bloodbank-ephemeral-{consumer}.service"


def _own_cgroup() -> str:
    try:
        lines = Path("/proc/self/cgroup").read_text().splitlines()
    except OSError:
        raise ContainmentError("cgroup unavailable") from None
    if len(lines) != 1 or not lines[0].startswith("0::/"):
        raise ContainmentError("unified cgroup required")
    return lines[0][3:]


def _unit_properties(unit: str) -> dict[str, str]:
    argv = ["systemctl", "--user", "show", unit]
    for name in _PROPERTIES:
        argv += ["-p", name]
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        raise ContainmentError("service manager unavailable") from None
    return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)


class Fence:
    """Proof that earlier owners are gone. Constructing it is the proof.

    Raises unless this process is the consumer's unit's main process, or the
    owner that process started, and nothing else is in the unit's cgroup. Build
    it before starting anything else.
    """

    def __init__(self, consumer: str):
        unit, own = unit_name(consumer), _own_cgroup()
        values = _unit_properties(unit)
        main = os.getpid() if values.get("MainPID") == str(os.getpid()) else os.getppid()
        if (values.get("Id") != unit or values.get("ControlGroup") != own or own.rsplit("/", 1)[-1] != unit
                or values.get("MainPID") != str(main)):
            raise ContainmentError("not this consumer's service")
        # mixed: a stop signals only the main process, so accepted work can drain;
        # whatever is left when it ends is killed with the cgroup.
        if values.get("KillMode") != "mixed" or values.get("SendSIGKILL") != "yes" or values.get("TimeoutStopUSec") in (None, "infinity"):
            raise ContainmentError("service does not contain its processes")
        self.path = CGROUP_ROOT / own.lstrip("/")
        if self.members() != {main, os.getpid()}:
            raise ContainmentError("earlier processes survive")
        self.consumer, self.pid = consumer, os.getpid()

    def covers(self, consumer: str) -> bool:
        return self.consumer == consumer and self.pid == os.getpid()

    def swapless(self) -> bool:
        """No process of this service can be written to swap."""
        try:
            return (self.path / "memory.swap.max").read_text().strip() == "0"
        except OSError:
            return False

    def members(self) -> set[int]:
        found: set[int] = set()
        try:
            for procs in [self.path / "cgroup.procs", *self.path.glob("**/*/cgroup.procs")]:
                found.update(int(line) for line in procs.read_text().split())
        except (OSError, ValueError):
            raise ContainmentError("cgroup unreadable") from None
        return found

    def clear(self, timeout: float = 10) -> None:
        """Kill everything in the unit but this process, and see it gone."""
        deadline = time.monotonic() + timeout
        while others := self.members() - {os.getpid()}:
            if time.monotonic() >= deadline:
                raise ContainmentError("processes survive")
            for pid in others:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            time.sleep(0.01)
