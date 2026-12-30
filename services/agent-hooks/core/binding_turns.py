"""Durable native-binding turn accounting, keyed by a pinned hook invocation."""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path


def account(harness: str, native_id: str, incarnation: str, event_id: str | None,
            submitted_at: str, prompt: bool) -> tuple[int, str, str] | None:
    """Advance once for each prompt; return the exact stored result on replay.

    SQLite's immediate transaction serializes direct concurrent publishers as well
    as hub publishers. A pinned event id is mandatory for replay-safe counting;
    absent identity cannot manufacture a certified binding.
    """
    if not native_id:
        return None
    if not event_id:
        raise ValueError("pinned event ID required")
    try:
        capacity = int(os.environ.get("BB_BINDING_LEDGER_CAPACITY", "100000"))
    except ValueError:
        raise ValueError("invalid ledger capacity") from None
    if capacity < 1:
        raise ValueError("ledger capacity must be positive")
    state = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
    root = state / "33god/agent-hooks" / harness
    root.mkdir(parents=True, exist_ok=True)
    db = root / "binding-turns.sqlite3"
    # Session identifiers are hashed, but the store is still private telemetry.
    fd = os.open(db, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    native_key = hashlib.sha256(native_id.encode()).hexdigest()
    key = hashlib.sha256((native_id + "\0" + incarnation).encode()).hexdigest()
    with sqlite3.connect(db, timeout=0.25) as con:
        con.execute("CREATE TABLE IF NOT EXISTS binding (id TEXT PRIMARY KEY, seq INTEGER NOT NULL, submitted_at TEXT NOT NULL)")
        con.execute("CREATE TABLE IF NOT EXISTS invocation (id TEXT PRIMARY KEY, native_key TEXT NOT NULL, binding_id TEXT NOT NULL, incarnation TEXT NOT NULL, seq INTEGER NOT NULL, submitted_at TEXT NOT NULL)")
        con.execute("CREATE INDEX IF NOT EXISTS invocation_by_binding ON invocation(binding_id)")
        con.execute("BEGIN IMMEDIATE")
        if event_id:
            prior = con.execute("SELECT native_key, incarnation, seq, submitted_at FROM invocation WHERE id=?", (event_id,)).fetchone()
            if prior:
                if prior[0] != native_key:
                    raise ValueError("invocation reused for a different native session")
                return int(prior[2]), str(prior[3]), str(prior[1])
        if con.execute("SELECT COUNT(*) FROM invocation").fetchone()[0] >= capacity:
            raise RuntimeError("binding ledger capacity exhausted")
        current = con.execute("SELECT seq, submitted_at FROM binding WHERE id=?", (key,)).fetchone()
        if prompt:
            seq = (int(current[0]) if current else 0) + 1
            con.execute("INSERT INTO binding VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET seq=excluded.seq, submitted_at=excluded.submitted_at", (key, seq, submitted_at))
            current = (seq, submitted_at)
        if not current:
            return None
        if event_id:
            con.execute("INSERT INTO invocation VALUES (?, ?, ?, ?, ?, ?)", (event_id, native_key, key, incarnation, *current))
        return int(current[0]), str(current[1]), incarnation
