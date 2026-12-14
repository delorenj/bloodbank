"""Process-local one-use secret records; no network or filesystem operations."""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field

import wire


def wipe(value: bytearray) -> None:
    value[:] = b"\0" * len(value)


@dataclass(repr=False)
class Record:
    binding: tuple
    deadline: float
    secret: bytearray = field(repr=False)


class Store:
    def __init__(self, ttl: float = 300, *, clock=time.monotonic, sweep_interval: float = 1):
        if not 0 < ttl <= 300 or not 0 < sweep_interval <= 1:
            raise ValueError("invalid lifetime")
        self.ttl, self.clock = ttl, clock
        self.records: dict[str, Record] = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.sweeper = threading.Thread(target=self._sweep, args=(sweep_interval,), daemon=True)
        self.sweeper.start()

    def _expire_locked(self) -> None:
        now = self.clock()
        for handle, record in list(self.records.items()):
            if record.deadline <= now:
                wipe(record.secret)
                del self.records[handle]

    def _sweep(self, interval: float) -> None:
        while not self.stop.wait(interval):
            with self.lock:
                self._expire_locked()

    def put(self, secret: bytearray, binding: tuple) -> tuple[str, float]:
        if not 1 <= len(secret) <= 1024:
            raise ValueError("invalid secret")
        with self.lock:
            if self.stop.is_set():
                raise RuntimeError("store closed")
            self._expire_locked()
            while True:
                handle = wire.b64encode(secrets.token_bytes(32))
                if handle not in self.records:
                    break
            deadline = self.clock() + self.ttl
            self.records[handle] = Record(binding, deadline, secret)
            return handle, deadline

    def matches(self, handle: str, binding: tuple) -> bool | None:
        """Return False for a live wrong binding; None if missing or expired."""
        with self.lock:
            self._expire_locked()
            record = self.records.get(handle)
            return None if record is None else record.binding == binding

    def redeem(self, handle: str, binding: tuple) -> bytearray | None:
        with self.lock:
            self._expire_locked()
            record = self.records.get(handle)
            if record is None or record.binding != binding:
                return None
            del self.records[handle]
            return record.secret

    def close(self) -> None:
        self.stop.set()
        self.sweeper.join()
        with self.lock:
            for record in self.records.values():
                wipe(record.secret)
            self.records.clear()
