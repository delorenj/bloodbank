"""Bounded, durable orchestration for a verified native operation.

This module is not wired to a handler. All instances must use the same local
SQLite file and lock directory on a filesystem supporting flock and SQLite
locking. IDs are opaque, already verified by the caller, and must not be reused
for distinct operations. Never use prompt text or a working directory as an ID.

The lookup is an authority supplied by the adapter, not a search heuristic.
RETRY_SAFE means the previous generation has not committed *and cannot ever
commit*, including a request not yet delivered or still running. An absent
search result alone is UNKNOWN. The effect receives the ID and generation so an
adapter can implement the necessary downstream fence. Without such a fence it
must never return RETRY_SAFE while a prior effect might still commit.

The caller's deadline is an absolute time.monotonic() value. Work runs on a
daemon thread: a timed-out callback cannot be cancelled and may finish later.
Do not use this as a general job queue; the future adapter must bound its own
callback resources. Results must be JSON values; no input/prompt is stored.
Records (including terminal ones) are deliberately retained: this helper does
not own a safe retention horizon or a binding/provenance store.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import queue
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable


class Finding(Enum):
    UNKNOWN = "unknown"
    COMMITTED = "committed"
    RETRY_SAFE = "retry_safe"


@dataclass(frozen=True)
class Lookup:
    finding: Finding
    value: Any = None


@dataclass(frozen=True)
class Result:
    # pending also covers unknown completion; unavailable means no decision was
    # obtained (e.g. persistence/lock error), not that an effect did not occur.
    status: str
    value: Any = None
    generation: int | None = None


class IntakeExecution:
    def __init__(self, database: str | Path, lock_directory: str | Path):
        self.database = str(database)
        self.lock_directory = Path(lock_directory)

    def run(self, operation_id: str | None, deadline: float,
            effect: Callable[[str, int], Any],
            lookup: Callable[[str, int], Lookup]) -> Result:
        if operation_id is None or operation_id == "":
            return Result("skipped")
        if not isinstance(operation_id, str):
            return Result("skipped")
        if time.monotonic() >= deadline:
            return Result("pending")
        results: queue.Queue[Result] = queue.Queue(maxsize=1)

        def work() -> None:
            try:
                result = self._run(operation_id, deadline, effect, lookup)
            except BaseException:
                # Callback failures and persistence errors are uncertain, never
                # evidence that an external operation did not commit.
                result = Result("unavailable")
            results.put(result)

        try:
            threading.Thread(target=work, daemon=True).start()
        except Exception:
            # No worker was started on normal construction/start failure.
            # Preserve existing pending records for reconciliation on retry.
            return Result("unavailable")
        try:
            return results.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            return Result("pending")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database, timeout=0, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE IF NOT EXISTS intake_attempts ("
                       "operation_id TEXT PRIMARY KEY, generation INTEGER NOT NULL, "
                       "status TEXT NOT NULL, result TEXT)")
            return db
        except BaseException:
            db.close()
            raise

    @staticmethod
    def _encode(value: Any) -> str:
        # Encode before recording so serialization errors remain uncertain.
        return json.dumps(value, allow_nan=False, ensure_ascii=True)

    def _run(self, operation_id: str, deadline: float,
             effect: Callable[[str, int], Any],
             lookup: Callable[[str, int], Lookup]) -> Result:
        # Persistent lock files must never be unlinked: unlinking permits two
        # different inodes to guard the same ID across processes.
        self.lock_directory.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(operation_id.encode("utf-8")).hexdigest() + ".lock"
        with open(self.lock_directory / name, "a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return Result("pending")
            with closing(self._connect()) as db:
                if time.monotonic() >= deadline:
                    return Result("pending")
                row = db.execute("SELECT generation, status, result FROM intake_attempts "
                                 "WHERE operation_id = ?", (operation_id,)).fetchone()
                if row is None:
                    generation = 1
                    db.execute("INSERT INTO intake_attempts VALUES (?, ?, 'pending', NULL)",
                               (operation_id, generation))
                else:
                    generation, status, value = row
                    if status == "done":
                        return Result("done", json.loads(value), generation)
                    observation = lookup(operation_id, generation)
                    if not isinstance(observation, Lookup):
                        return Result("pending", generation=generation)
                    if observation.finding is Finding.COMMITTED:
                        encoded = self._encode(observation.value)
                        changed = db.execute("UPDATE intake_attempts SET status='done', result=? "
                                             "WHERE operation_id=? AND generation=? AND status='pending'",
                                             (encoded, operation_id, generation)).rowcount
                        return (Result("done", json.loads(encoded), generation) if changed
                                else Result("pending", generation=generation))
                    if observation.finding is not Finding.RETRY_SAFE:
                        return Result("pending", generation=generation)
                    if time.monotonic() >= deadline:
                        return Result("pending", generation=generation)
                    previous = generation
                    generation += 1
                    changed = db.execute("UPDATE intake_attempts SET generation=? WHERE operation_id=? "
                                         "AND generation=? AND status='pending'",
                                         (generation, operation_id, previous)).rowcount
                    if not changed:
                        return Result("pending", generation=previous)
        # The decision is durable before the effect. Other callers can reconcile
        # while it runs; a retry requires the lookup's actual downstream fence.
        if time.monotonic() >= deadline:
            return Result("pending", generation=generation)
        value = effect(operation_id, generation)
        encoded = self._encode(value)
        with closing(self._connect()) as db:
            changed = db.execute("UPDATE intake_attempts SET status='done', result=? "
                                 "WHERE operation_id=? AND generation=? AND status='pending'",
                                 (encoded, operation_id, generation)).rowcount
        if changed:
            return Result("done", json.loads(encoded), generation)
        # A newer generation or reconciled outcome wins; never overwrite it.
        return Result("pending", generation=generation)
