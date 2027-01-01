"""Durable, payload-free hook execution receipts and read-only projections.

Claims prevent a delivered invocation from running a handler twice. A crash
does not cause arbitrary shell side effects to be replayed: interrupted work is
marked failed on startup. The journal never stores hook input or output.
"""
from __future__ import annotations

import json
import hashlib
import os
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from child_evidence import child_evidence
from facts import (INVOCATION_TYPE, SNAPSHOT_TYPE, MAX_TIMELINE, HEARTBEAT_KEYS, envelope,
                   expires_at, serialize, snapshot_projection)

SCHEMA_VERSION = 1
TERMINAL = frozenset({"succeeded", "failed", "timed_out", "skipped", "interrupted"})
PENDING_EXECUTION = frozenset({"selected", "started"})
# How long one statement waits for ANOTHER process's lock. In-process writers
# never reach it: they queue on ReceiptStore's write mutex instead.
BUSY_TIMEOUT = max(0.0, float(os.environ.get("HOOK_HUB_JOURNAL_BUSY_TIMEOUT", "2.0")))
# How long a writer queues behind the other in-process writers before the write
# is refused (JournalBusy) instead of parking its dispatch indefinitely.
QUEUE_TIMEOUT = max(0.0, float(os.environ.get("HOOK_HUB_JOURNAL_QUEUE_TIMEOUT", "3.0")))
# WAL + NORMAL fsyncs at checkpoints, not at every commit (FULL cost ~4 ms a
# commit, six commits a hook).
SYNC_LEVELS = {"OFF", "NORMAL", "FULL", "EXTRA"}
SYNC_LEVEL = os.environ.get("HOOK_HUB_JOURNAL_SYNC", "NORMAL").upper()
WAIT_SAMPLES = 1024


class JournalBusy(sqlite3.OperationalError):
    """The in-process write queue did not drain within its bound."""


def execution_row(row: sqlite3.Row) -> dict[str, Any]:
    """Expose PubAck sequences as integers, including values beyond SQLite INTEGER.

    The decimal TEXT companion avoids SQLite's numeric affinity converting a
    large numeric string to an imprecise REAL; legacy integer and NULL rows are
    retained untouched. The companion is internal, not part of the API/fact.
    """
    item = dict(row)
    decimal = item.pop("seq_decimal", None)
    if decimal is not None:
        item["seq"] = int(decimal)
    return item


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def identifier(value: Any) -> str:
    """Identifiers are scalars only, bounded independently of input size."""
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return ""
    raw = str(value)
    if len(raw) > 256 or "\x00" in raw:
        return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()
    return raw


def payload_sources(req: dict[str, Any]) -> list[dict]:
    payload = req.get("payload")
    if not isinstance(payload, dict):
        return []
    return [item for item in (payload, payload.get("extra"), payload.get("properties"))
            if isinstance(item, dict)]


def payload_identifier(req: dict[str, Any], names: tuple[str, ...]) -> str:
    for source in payload_sources(req):
        for name in names:
            found = identifier(source.get(name))
            if found:
                return found
    return ""


def native_session_id(req: dict[str, Any]) -> str:
    for source in (*payload_sources(req), req):
        for key in ("session_id", "sessionId", "sessionID", "thread_id", "threadId"):
            found = identifier(source.get(key))
            if found:
                return found
    env = req.get("env") if isinstance(req.get("env"), dict) else {}
    return identifier(env.get("CLAUDE_CODE_SESSION_ID") or env.get("CODEX_THREAD_ID"))


def invocation_identity(req: dict[str, Any]) -> tuple[str, str]:
    """Use a real event identity; repeated text is never an identity.

    Tool call ids are scoped by native event so pre/post each dispatch once.
    Events lacking a stable upstream id get a fresh UUID, explicitly labelled
    generated so observability does not claim cross-process deduplication.
    """
    key = identifier(req.get("invocation_id"))
    kind = "provided"
    if not key:
        key = payload_identifier(req, ("hook_event_id", "event_id", "eventId", "invocation_id"))
        if key:
            kind = "native_event"
    if not key and str(req.get("native", "")).lower() in {
        "pretooluse", "posttooluse", "posttoolusefailure", "pretoolusefailure",
        "on_tool_start", "on_tool_end", "beforetool", "aftertool",
        "tool.execute.before", "tool.execute.after", "pre_tool_use", "post_tool_use",
        "pre_tool_call", "post_tool_call",
    }:
        key = payload_identifier(req, ("tool_use_id", "tool_call_id", "toolCallId", "call_id", "callID"))
        if key:
            kind = "tool_call"
    if not key:
        return str(uuid.uuid4()), "generated"
    scope = json.dumps([req.get("cli"), req.get("native"), native_session_id(req), key])
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "33god:hook:" + scope)), kind


class ReceiptStore:
    def __init__(self, path: Path, *, debounce: float = 0.0, max_delay: float = 10.0,
                 clock: Callable[[], float] = time.time, sync: str | None = None,
                 queue_timeout: float | None = None) -> None:
        """`debounce` is the quiet window an unsettled invocation waits before
        its latest revision becomes publishable; `max_delay` caps that wait
        from the first unpublished change. Both are seconds on `clock`.
        """
        self.sync = (sync or SYNC_LEVEL).upper()
        if self.sync not in SYNC_LEVELS:
            raise ValueError(f"invalid journal sync level: {sync!r}")
        self.queue_timeout = QUEUE_TIMEOUT if queue_timeout is None else max(0.0, float(queue_timeout))
        self._waits: deque[float] = deque(maxlen=WAIT_SAMPLES)
        self._writes = 0
        self._queue_timeouts = 0
        self._wait_max = 0.0
        self._stats_lock = threading.Lock()
        self.debounce = max(float(debounce), 0.0)
        self.max_delay = max(float(max_delay), self.debounce)
        self.clock = clock
        self.path = path.expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout = BUSY_TIMEOUT
        self._local = threading.local()
        self._native_local = threading.local()
        # Reentrant so an accidental nested write commits early instead of
        # deadlocking the daemon.
        self._write_lock = threading.RLock()
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS invocations (
                    invocation_id TEXT PRIMARY KEY,
                    cli TEXT NOT NULL, native TEXT NOT NULL, role TEXT,
                    event_type TEXT, session_id TEXT, identity_kind TEXT NOT NULL,
                    received_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'received', deduplicated INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS executions (
                    invocation_id TEXT NOT NULL REFERENCES invocations ON DELETE CASCADE,
                    handler_id TEXT NOT NULL, mode TEXT NOT NULL,
                    status TEXT NOT NULL, reason TEXT, selected_at TEXT NOT NULL,
                    started_at TEXT, finished_at TEXT, duration_ms REAL, exit_code INTEGER,
                    event_id TEXT, event_type TEXT, publish_status TEXT,
                    PRIMARY KEY (invocation_id, handler_id)
                );
                CREATE TABLE IF NOT EXISTS receipt_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    invocation_id TEXT NOT NULL REFERENCES invocations ON DELETE CASCADE,
                    handler_id TEXT, status TEXT NOT NULL, reason TEXT, at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS recovery_holds (
                    invocation_id TEXT NOT NULL REFERENCES invocations ON DELETE CASCADE,
                    handler_id TEXT NOT NULL,
                    PRIMARY KEY (invocation_id, handler_id)
                );
                CREATE INDEX IF NOT EXISTS invocation_recent ON invocations(received_at DESC);
                CREATE INDEX IF NOT EXISTS invocation_cli ON invocations(cli, native, received_at DESC);
                CREATE INDEX IF NOT EXISTS receipt_invocation ON receipt_events(invocation_id, sequence);
                CREATE TABLE IF NOT EXISTS observation_metadata (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS observation_outbox (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE, envelope TEXT,
                    created_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT
                );
                CREATE TABLE IF NOT EXISTS observation_revisions (
                    invocation_id TEXT PRIMARY KEY REFERENCES invocations ON DELETE CASCADE,
                    sequence INTEGER NOT NULL
                );
            """)
            # A claimed dispatch remains open until its complete selection commits.
            columns = {row[1] for row in db.execute("PRAGMA table_info(invocations)")}
            for name in ("selection_open", "selection_incomplete"):
                if name not in columns:
                    try:
                        db.execute(f"ALTER TABLE invocations ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc):
                            raise
            # Attribution is pinned once, off the native response path. NULL/NULL
            # preserves old rows and identifies a new row awaiting resolution.
            for name, sql_type in (("project", "TEXT"), ("project_kind", "TEXT"),
                                   ("referenced_project", "TEXT"),
                                   ("referenced_project_looked", "INTEGER NOT NULL DEFAULT 0"),
                                   ("attribution_pending", "INTEGER NOT NULL DEFAULT 0")):
                if name not in columns:
                    try:
                        db.execute(f"ALTER TABLE invocations ADD COLUMN {name} {sql_type}")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc):
                            raise
            # Additive v3 outbox columns. A pending row that carries a
            # coalesce key is replaced by the next revision of the same thing
            # instead of queueing behind it; due_at defers unsettled work.
            columns = {row[1] for row in db.execute("PRAGMA table_info(observation_outbox)")}
            for name, kind in (("coalesce_key", "TEXT"), ("due_at", "REAL"), ("deadline", "REAL")):
                if name not in columns:
                    try:
                        db.execute(f"ALTER TABLE observation_outbox ADD COLUMN {name} {kind}")
                    except sqlite3.OperationalError as exc:
                        # Another opener of the same journal migrated first.
                        if "duplicate column" not in str(exc):
                            raise
            db.execute("CREATE INDEX IF NOT EXISTS outbox_coalesce ON observation_outbox(coalesce_key)")
            # Unfinished work is a handful of rows among ~10^6; the reconciler
            # and startup recovery look them up every 30 s without a scan.
            db.execute("CREATE INDEX IF NOT EXISTS executions_pending ON executions(selected_at) "
                       "WHERE status IN ('selected','started')")
            db.execute("CREATE INDEX IF NOT EXISTS invocations_received ON invocations(received_at) "
                       "WHERE status='received'")
            db.execute("CREATE INDEX IF NOT EXISTS invocations_attribution_pending ON invocations(attribution_pending) "
                       "WHERE attribution_pending IN (1,2)")
            # Nullable additions do not classify or rewrite historical evidence.
            columns = {row[1] for row in db.execute("PRAGMA table_info(executions)")}
            for name, kind in (("child_exit_code", "INTEGER"), ("child_state", "TEXT"), ("failure_category", "TEXT"),
                               ("stream", "TEXT"), ("seq", "INTEGER"), ("seq_decimal", "TEXT")):
                if name not in columns:
                    try:
                        db.execute(f"ALTER TABLE executions ADD COLUMN {name} {kind}")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc):
                            raise
            db.execute("PRAGMA user_version = 4")
            db.execute("INSERT OR IGNORE INTO observation_metadata(key,value) VALUES('hub_id',?)", (str(uuid.uuid4()),))
            self.hub_id = db.execute("SELECT value FROM observation_metadata WHERE key='hub_id'").fetchone()[0]
        self.path.chmod(0o600)

    def _connection(self) -> sqlite3.Connection:
        """This thread's long-lived connection.

        DW-55: every journal call used to open a connection and close it again.
        Each close by the last open connection checkpoints the whole WAL into
        the 400 MB file and deletes it under an exclusive lock: ~10 ms per call
        against ~1 ms on a kept connection, so hook bursts (165 writes/s) queued
        past the 2 s busy timeout and the losing write raised. A kept
        connection per executor thread is reused for the life of the daemon.
        """
        db = getattr(self._local, "db", None)
        if db is None:
            timeout = getattr(self._native_local, 'timeout', self.busy_timeout)
            db = sqlite3.connect(self.path, timeout=timeout)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(f"PRAGMA synchronous={self.sync}")
            self._local.db = db
        return db

    def _discard(self) -> None:
        db, self._local.db = getattr(self._local, "db", None), None
        if db is not None:
            try:
                db.close()
            except sqlite3.Error:
                pass

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            db = self._connection()
            with db:
                yield db
        except sqlite3.Error:
            # A connection that failed is rebuilt on next use; cheap, and it
            # can never carry a broken state into the next hook.
            self._discard()
            raise

    def native_call(self, method: str, *args, timeout: float = 0.025, **kwargs):
        """Bound lock acquisition for response-path bookkeeping, never abandon a running write."""
        self._native_local.timeout = timeout
        try:
            db = getattr(self._local, "db", None)
            if db is not None:
                db.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
            return getattr(self, method)(*args, **kwargs)
        finally:
            db = getattr(self._local, "db", None)
            if db is not None:
                db.execute(f"PRAGMA busy_timeout={int(self.busy_timeout * 1000)}")
            del self._native_local.timeout

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """One write transaction.

        Writers in this process take turns on a mutex rather than racing for
        SQLite's file lock: the busy handler polls, is not fair, and under a
        burst let one of 32 executor threads lose for 2 s and raise (DW-55).
        The busy timeout now only waits for another process (state-maintain).
        """
        queued = time.monotonic()
        queue_timeout = min(self.queue_timeout, getattr(self._native_local, 'timeout', self.queue_timeout))
        if not self._write_lock.acquire(timeout=queue_timeout):
            with self._stats_lock:
                self._queue_timeouts += 1
            raise JournalBusy(f"journal write queue did not drain in {self.queue_timeout:g}s")
        waited = time.monotonic() - queued
        with self._stats_lock:
            self._writes += 1
            self._waits.append(waited)
            self._wait_max = max(self._wait_max, waited)
        try:
            with self._transaction() as db:
                yield db
        finally:
            self._write_lock.release()

    def write_stats(self) -> dict[str, float | int]:
        """How hard the write mutex is pressed: the measure of journal headroom."""
        with self._stats_lock:
            waits = sorted(self._waits)
            writes, timeouts, peak = self._writes, self._queue_timeouts, self._wait_max
        def pct(q: float) -> float:
            return round(waits[min(int(len(waits) * q), len(waits) - 1)] * 1000, 2) if waits else 0.0
        return {"writes": writes, "queue_timeouts": timeouts, "wait_p50_ms": pct(0.5),
                "wait_p99_ms": pct(0.99), "wait_max_ms": round(peak * 1000, 2)}

    @contextmanager
    def reader(self) -> Iterator[sqlite3.Connection]:
        """Reads never wait for writers (WAL) and never hold the write mutex."""
        with self._transaction() as db:
            yield db

    def close(self) -> None:
        """Close this thread's connection (others close with their threads)."""
        self._discard()

    def recover(self, keep: Iterable[tuple[str, str]] = ()) -> None:
        """Previously started side effects are uncertain; never replay them.

        The one exception is publisher work the previous hub wrote to the publish spool (`keep`: its
        (invocation, handler) keys): that row stays pending for the replay. A row the previous hub
        marked `spooled` whose spool file is gone cannot be replayed and fails as `spool_lost`.
        """
        at = now_iso()
        kept = {tuple(key) for key in keep}
        with self.connect() as db:
            # A crash before background resolution must not strand the receipt.
            # No native context was persisted, so pin the honest service fallback.
            pending_attribution = db.execute(
                "SELECT invocation_id FROM invocations WHERE attribution_pending IN (1,2)"
            ).fetchall()
            db.execute("""UPDATE invocations SET project='hook-hub', project_kind='service',
                       referenced_project_looked=1, attribution_pending=0 WHERE attribution_pending IN (1,2)""")
            # Settled receipts need an observation too: the recovery loops below
            # otherwise only revisit active or received invocations.
            for (iid,) in pending_attribution:
                self._observe(db, iid, at)
            # Reconstruct durable holds before any recovery settlement. A spool
            # can precede the child's first successful journal write, or outlive
            # its terminal write. Never manufacture or overwrite an outcome.
            old_holds = {tuple(row) for row in db.execute("SELECT invocation_id,handler_id FROM recovery_holds")}
            for iid, handler_id in old_holds - kept:
                db.execute("UPDATE invocations SET selection_incomplete=1 WHERE invocation_id=?", (iid,))
                db.execute("INSERT INTO receipt_events(invocation_id,handler_id,status,reason,at) VALUES(?,?,'failed','spool_lost',?)", (iid, handler_id, at))
            db.execute("DELETE FROM recovery_holds")
            for iid, handler_id in kept:
                db.execute("""INSERT OR IGNORE INTO recovery_holds(invocation_id,handler_id)
                    SELECT invocation_id,? FROM invocations WHERE invocation_id=?""", (handler_id, iid))
                db.execute("UPDATE invocations SET status='received',updated_at=? WHERE invocation_id=?", (at, iid))
            # Selection may have failed before any child was recorded. On restart
            # its complete intent is unknowable; never infer success or replay it.
            db.execute("UPDATE invocations SET selection_incomplete=1,selection_open=0 WHERE selection_open=1")
            rows = db.execute("SELECT invocation_id, handler_id, reason FROM executions WHERE status IN ('selected','started')").fetchall()
            for iid, handler_id, reason in rows:
                if (iid, handler_id) in kept:
                    continue
                why = "spool_lost" if reason == "spooled" else "hub_restarted"
                db.execute("UPDATE executions SET status='failed',reason=?,finished_at=? WHERE invocation_id=? AND handler_id=?", (why, at, iid, handler_id))
                db.execute("INSERT INTO receipt_events(invocation_id,handler_id,status,reason,at) VALUES(?,?,'failed',?,?)", (iid, handler_id, why, at))
                self._finish(db, iid, at)
                self._observe(db, iid, at)
            owed = {iid for iid, _ in kept}
            for iid in owed:
                if db.execute("SELECT 1 FROM invocations WHERE invocation_id=?", (iid,)).fetchone():
                    self._observe(db, iid, at)
            for row in db.execute("SELECT invocation_id FROM invocations WHERE status='received'").fetchall():
                if row[0] in owed:
                    continue
                db.execute("UPDATE invocations SET status='failed',updated_at=? WHERE invocation_id=?", (at, row[0]))
                db.execute("INSERT INTO receipt_events(invocation_id,status,reason,at) VALUES(?,'failed','hub_restarted',?)", (row[0], at))
                self._observe(db, row[0], at)

    def claim(self, invocation: dict[str, Any], *, selection_open: bool = False) -> bool:
        at = now_iso()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute("""INSERT OR IGNORE INTO invocations
                (invocation_id,cli,native,role,event_type,session_id,identity_kind,received_at,updated_at,selection_open,project,project_kind,attribution_pending)
                VALUES(:invocation_id,:cli,:native,:role,:event_type,:session_id,:identity_kind,:received_at,:received_at,:selection_open,:project,:project_kind,:attribution_pending)""",
                {"project": "hook-hub", "project_kind": "service", "attribution_pending": 0,
                 **invocation, "selection_open": int(selection_open)})
            fresh = cur.rowcount == 1
            if not fresh:
                db.execute("UPDATE invocations SET deduplicated=deduplicated+1, updated_at=? WHERE invocation_id=?", (at, invocation["invocation_id"]))
            db.execute("INSERT INTO receipt_events(invocation_id,status,at) VALUES(?,?,?)", (invocation["invocation_id"], "received" if fresh else "deduplicated", at))
            self._observe(db, invocation["invocation_id"], at)
            return fresh

    def record_duplicate(self, invocation_id: str, count: int = 1) -> bool:
        """Atomically account for a coalesced batch if its durable claim exists."""
        if count < 1:
            raise ValueError("duplicate count must be positive")
        at = now_iso()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute("UPDATE invocations SET deduplicated=deduplicated+?, updated_at=? WHERE invocation_id=?", (count, at, invocation_id))
            if not updated.rowcount:
                return False
            db.execute("INSERT INTO receipt_events(invocation_id,status,at) VALUES(?,'deduplicated',?)", (invocation_id, at))
            self._observe(db, invocation_id, at)
            return True

    def pending_attribution(self, limit: int = 64) -> list[tuple[str, int]]:
        with self.reader() as db:
            return [tuple(row) for row in db.execute(
                "SELECT invocation_id,attribution_pending FROM invocations WHERE attribution_pending IN (1,2) LIMIT ?", (limit,))]

    def fallback_attribution_batch(self, limit: int = 1) -> int:
        """Pin a bounded batch of already claimed overloads without native payloads."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT invocation_id FROM invocations WHERE attribution_pending=2 LIMIT ?", (limit,)).fetchall()
            for (iid,) in rows:
                db.execute("""UPDATE invocations SET project='hook-hub', project_kind='service',
                    referenced_project=NULL, referenced_project_looked=1, attribution_pending=0
                    WHERE invocation_id=? AND attribution_pending=2""", (iid,))
                self._observe(db, iid, now_iso())
            return len(rows)

    def pin_attribution(self, iid: str, value: str, kind: str, referenced_project: str | None = None) -> bool:
        """Resolve once; subsequent revisions and duplicate deliveries keep the pair."""
        if referenced_project is not None:
            from core.attribution import _id
            if not _id(referenced_project):
                raise ValueError("invalid referenced project")
        if not isinstance(value, str) or not value or "\x00" in value or kind not in {
            "project", "domain", "agent", "directory", "service"
        }:
            raise ValueError("invalid attribution")
        with self.connect() as db:
            cur = db.execute("""UPDATE invocations SET project=?, project_kind=?, referenced_project=?, referenced_project_looked=1, attribution_pending=0
                WHERE invocation_id=? AND attribution_pending=1""", (value, kind, referenced_project, iid))
            if cur.rowcount:
                self._observe(db, iid, now_iso())
            return bool(cur.rowcount)

    def select(self, iid: str, handler_id: str, mode: str, *, reason: str | None = None) -> None:
        self.select_all(iid, [(handler_id, mode, reason)])

    def select_all(self, iid: str, rows: list[tuple[str, str, str | None]]) -> None:
        """Every selection of one hook in ONE transaction and one revision.

        One write per handler used to leave the publisher `selected` when a
        later handler's write failed and took the dispatch down with it.
        """
        at = now_iso()
        with self.connect() as db:
            changed = False
            for handler_id, mode, reason in rows:
                status = "skipped" if reason else "selected"
                cur = db.execute("""INSERT OR IGNORE INTO executions
                    (invocation_id,handler_id,mode,status,reason,selected_at,finished_at)
                    VALUES(?,?,?,?,?,?,?)""", (iid, handler_id, mode, status, reason, at, at if reason else None))
                if cur.rowcount:
                    db.execute("INSERT INTO receipt_events(invocation_id,handler_id,status,reason,at) VALUES(?,?,?,?,?)", (iid, handler_id, status, reason, at))
                    changed = True
            db.execute("UPDATE invocations SET selection_open=0,updated_at=? WHERE invocation_id=?", (at, iid))
            self._finish(db, iid, at)
            self._observe(db, iid, at)

    def update(self, iid: str, handler_id: str, status: str, *, reason: str | None = None,
               duration_ms: float | None = None, exit_code: int | None = None,
               event_id: str | None = None, event_type: str | None = None,
               publish_status: str | None = None, stream: str | None = None, seq: int | None = None,
               mode: str = "async", child_exit_code: int | None = None,
               child_state: str | None = None, failure_category: str | None = None,
               started_at: str | None = None, finished_at: str | None = None, never_ran: bool = False) -> None:
        """`started_at` and `finished_at` are the run's own boundaries: this write may land seconds later.

        Without them the write's time stands in. `never_ran` clears the start of a handler that never spawned.
        """
        if status != "started" and status not in TERMINAL:
            raise ValueError("invalid execution status")
        evidence = child_evidence({"child_exit_code": child_exit_code, "child_state": child_state,
                                   "failure_category": failure_category})
        at = now_iso()
        with self.connect() as db:
            existing = db.execute("SELECT status FROM executions WHERE invocation_id=? AND handler_id=?", (iid, handler_id)).fetchone()
            held = db.execute("SELECT 1 FROM recovery_holds WHERE invocation_id=? AND handler_id=?", (iid, handler_id)).fetchone()
            if held and existing and existing[0] in TERMINAL:
                # A crash can leave a spool after the terminal receipt committed.
                # Replay must not overwrite that original outcome.
                if status in TERMINAL:
                    db.execute("DELETE FROM recovery_holds WHERE invocation_id=? AND handler_id=?", (iid, handler_id))
                    self._finish(db, iid, at)
                    self._observe(db, iid, at)
                return
            # A selection that was never journaled still gets its outcome.
            db.execute("""INSERT OR IGNORE INTO executions
                (invocation_id,handler_id,mode,status,selected_at) VALUES(?,?,?,'selected',?)""",
                (iid, handler_id, mode, at))
            db.execute("""UPDATE executions SET status=?, reason=?,
                started_at=CASE WHEN ? THEN NULL ELSE COALESCE(?,started_at) END,
                finished_at=?,
                duration_ms=?,exit_code=?,
                event_id=CASE WHEN publish_status='stored' THEN event_id ELSE ? END,
                event_type=CASE WHEN publish_status='stored' THEN event_type ELSE ? END,
                stream=CASE WHEN publish_status='stored' THEN stream ELSE ? END,
                seq=CASE WHEN publish_status='stored' THEN seq ELSE ? END,
                seq_decimal=CASE WHEN publish_status='stored' THEN seq_decimal ELSE ? END,
                publish_status=CASE WHEN publish_status='stored' THEN publish_status ELSE ? END,
                child_exit_code=?,child_state=?,failure_category=?
                WHERE invocation_id=? AND handler_id=?""",
                (status, reason, never_ran, started_at or (at if status == "started" else None),
                 None if status == "started" else finished_at or at, duration_ms, exit_code,
                 event_id, event_type, stream, None if seq is not None and seq > 9223372036854775807 else seq,
                 str(seq) if seq is not None and seq > 9223372036854775807 else None,
                 publish_status, evidence["child_exit_code"],
                 evidence["child_state"], evidence["failure_category"], iid, handler_id))
            db.execute("INSERT INTO receipt_events(invocation_id,handler_id,status,reason,at) VALUES(?,?,?,?,?)", (iid, handler_id, status, reason, at))
            if status in TERMINAL:
                db.execute("DELETE FROM recovery_holds WHERE invocation_id=? AND handler_id=?", (iid, handler_id))
            self._finish(db, iid, at)
            self._observe(db, iid, at)

    def interrupt(self, iid: str, handler_id: str, reason: str = "shutdown_grace_expired") -> None:
        """Cancellation cannot overwrite a terminal transport receipt."""
        at = now_iso()
        with self.connect() as db:
            cur = db.execute("""UPDATE executions SET status='interrupted',reason=?,finished_at=?,
                publish_status=CASE WHEN handler_id='bloodbank-publisher' THEN 'unknown' ELSE publish_status END
                WHERE invocation_id=? AND handler_id=? AND status IN ('selected','started')""",
                (reason, at, iid, handler_id))
            if cur.rowcount:
                db.execute("INSERT INTO receipt_events(invocation_id,handler_id,status,reason,at) VALUES(?,?,'interrupted',?,?)", (iid, handler_id, reason, at))
                self._finish(db, iid, at)
                self._observe(db, iid, at)

    def spool(self, rows: Iterable[tuple[str, str]], reason: str = "hub_restart") -> int:
        """Publisher work handed to the next hub through the publish spool stays pending.

        The execution goes back to `selected` with reason `spooled` (never started, no publish status),
        so the invocation is not finished and no consumer reads it as lost; the next hub replays it.
        """
        at = now_iso()
        changed = 0
        with self.connect() as db:
            for iid, handler_id in rows:
                cur = db.execute("""UPDATE executions SET status='selected',reason='spooled',started_at=NULL,
                    finished_at=NULL,publish_status=NULL
                    WHERE invocation_id=? AND handler_id=? AND status IN ('selected','started')""",
                                 (iid, handler_id))
                if cur.rowcount:
                    changed += 1
                    db.execute("INSERT INTO receipt_events(invocation_id,handler_id,status,reason,at) VALUES(?,?,'spooled',?,?)", (iid, handler_id, reason, at))
                    db.execute("UPDATE invocations SET updated_at=? WHERE invocation_id=?", (at, iid))
                    self._observe(db, iid, at)
        return changed

    def interrupt_pending(self, reason: str = "shutdown_grace_expired",
                          keep: Iterable[tuple[str, str]] = ()) -> None:
        # A request can be canceled between claim and complete selection, or a
        # queued coroutine before its body starts. Finalize those receipts too.
        # `keep`: spooled publisher work, still owed to the next hub.
        kept = {tuple(key) for key in keep}
        with self.reader() as db:
            pending = db.execute("SELECT invocation_id,handler_id FROM executions WHERE status IN ('selected','started')").fetchall()
        for row in pending:
            if tuple(row) not in kept:
                self.interrupt(*row, reason=reason)
        owed = {iid for iid, _ in kept}
        at = now_iso()
        with self.connect() as db:
            rows = db.execute("SELECT invocation_id,handler_id FROM recovery_holds").fetchall()
            for iid, handler_id in rows:
                if (iid, handler_id) in kept:
                    continue
                db.execute("DELETE FROM recovery_holds WHERE invocation_id=? AND handler_id=?", (iid, handler_id))
                db.execute("UPDATE invocations SET selection_incomplete=1 WHERE invocation_id=?", (iid,))
                db.execute("INSERT INTO receipt_events(invocation_id,handler_id,status,reason,at) VALUES(?,?,'interrupted',?,?)", (iid, handler_id, reason, at))
                self._finish(db, iid, at)
                self._observe(db, iid, at)
            rows = db.execute("SELECT invocation_id FROM invocations WHERE status='received'").fetchall()
            for row in rows:
                if row[0] in owed:
                    continue
                db.execute("INSERT INTO receipt_events(invocation_id,status,reason,at) VALUES(?,'interrupted',?,?)", (row[0], reason, at))
                db.execute("UPDATE invocations SET status='interrupted',updated_at=? WHERE invocation_id=?", (at, row[0]))
                self._observe(db, row[0], at)

    def stale_work(self, before: str, limit: int = 200) -> dict[str, list[tuple[str, ...]]]:
        """Unfinished receipts older than `before` (ISO): what the reconciler judges."""
        with self.reader() as db:
            executions = [tuple(r) for r in db.execute(
                "SELECT invocation_id,handler_id FROM executions WHERE status IN ('selected','started') "
                "AND selected_at<? ORDER BY selected_at LIMIT ?", (before, limit))]
            received = [r[0] for r in db.execute(
                "SELECT invocation_id FROM invocations i WHERE status='received' AND received_at<? "
                "AND NOT EXISTS (SELECT 1 FROM executions e WHERE e.invocation_id=i.invocation_id "
                "AND e.status IN ('selected','started')) ORDER BY received_at LIMIT ?", (before, limit))]
        return {"executions": executions, "received": [(iid,) for iid in received]}

    def orphan(self, iid: str, handler_id: str | None, reason: str = "hub_orphaned") -> bool:
        """Record work the hub selected and lost track of as failed, never silently pending.

        With a handler: that execution, if still selected/started. Without: an
        invocation stuck `received` whose dispatch died before it finished.
        """
        at = now_iso()
        with self.connect() as db:
            if handler_id is not None:
                cur = db.execute("""UPDATE executions SET status='failed',reason=?,finished_at=?,
                    publish_status=CASE WHEN handler_id='bloodbank-publisher' THEN 'unknown' ELSE publish_status END
                    WHERE invocation_id=? AND handler_id=? AND status IN ('selected','started')""",
                    (reason, at, iid, handler_id))
                if not cur.rowcount:
                    return False
                db.execute("DELETE FROM recovery_holds WHERE invocation_id=? AND handler_id=?", (iid, handler_id))
                db.execute("INSERT INTO receipt_events(invocation_id,handler_id,status,reason,at) VALUES(?,?,'failed',?,?)", (iid, handler_id, reason, at))
                self._finish(db, iid, at)
            else:
                current = db.execute("SELECT status,selection_open FROM invocations WHERE invocation_id=?", (iid,)).fetchone()
                if db.execute("SELECT 1 FROM recovery_holds WHERE invocation_id=? LIMIT 1", (iid,)).fetchone():
                    return False
                if not current or current[0] != "received" or db.execute(
                        "SELECT 1 FROM executions WHERE invocation_id=? AND status IN ('selected','started') LIMIT 1", (iid,)).fetchone():
                    return False
                if current[1]:
                    db.execute("UPDATE invocations SET selection_open=0,selection_incomplete=1 WHERE invocation_id=?", (iid,))
                    self._finish(db, iid, at)
                    db.execute("INSERT INTO receipt_events(invocation_id,status,reason,at) VALUES(?,'failed','selection_unrecorded',?)", (iid, at))
                elif db.execute("SELECT 1 FROM executions WHERE invocation_id=? LIMIT 1", (iid,)).fetchone():
                    # Every handler ended; only the dispatch's own finish was lost.
                    self._finish(db, iid, at)
                    status = db.execute("SELECT status FROM invocations WHERE invocation_id=?", (iid,)).fetchone()[0]
                    db.execute("INSERT INTO receipt_events(invocation_id,status,at) VALUES(?,?,?)", (iid, status, at))
                else:
                    db.execute("UPDATE invocations SET status='failed',updated_at=? WHERE invocation_id=?", (at, iid))
                    db.execute("INSERT INTO receipt_events(invocation_id,status,reason,at) VALUES(?,'failed',?,?)", (iid, reason, at))
            self._observe(db, iid, at)
            return True

    @staticmethod
    def _finish(db: sqlite3.Connection, iid: str, at: str) -> None:
        db.execute("UPDATE invocations SET updated_at=? WHERE invocation_id=?", (at, iid))
        selection = db.execute("SELECT selection_open,selection_incomplete FROM invocations WHERE invocation_id=?", (iid,)).fetchone()
        if not selection or selection[0]:
            return
        if db.execute("SELECT 1 FROM recovery_holds WHERE invocation_id=? LIMIT 1", (iid,)).fetchone():
            db.execute("UPDATE invocations SET status='received' WHERE invocation_id=?", (iid,))
            return
        statuses = [r[0] for r in db.execute("SELECT status FROM executions WHERE invocation_id=?", (iid,))]
        if any(s in {"selected", "started"} for s in statuses):
            db.execute("UPDATE invocations SET status='received' WHERE invocation_id=?", (iid,))
            return
        result = ("failed" if selection[1] or any(s in {"failed", "timed_out"} for s in statuses)
                  else "interrupted" if "interrupted" in statuses
                  else "succeeded" if "succeeded" in statuses else "skipped")
        db.execute("UPDATE invocations SET status=?,updated_at=? WHERE invocation_id=?", (result, at, iid))

    def finish(self, iid: str) -> None:
        with self.connect() as db:
            at = now_iso()
            before = db.execute("SELECT status FROM invocations WHERE invocation_id=?", (iid,)).fetchone()
            if not before or before[0] != "received" or db.execute("SELECT 1 FROM executions WHERE invocation_id=? AND status IN ('selected','started') LIMIT 1", (iid,)).fetchone():
                return
            self._finish(db, iid, at)
            after = db.execute("SELECT status FROM invocations WHERE invocation_id=?", (iid,)).fetchone()
            if before and after and before[0] != after[0]:
                db.execute("INSERT INTO receipt_events(invocation_id,status,at) VALUES(?,?,?)", (iid, after[0], at))
                self._observe(db, iid, at)

    def _enqueue(self, db: sqlite3.Connection, ce_type: str, data: dict, at: str, *,
                 key: str | None = None, settled: bool = True) -> int:
        """Queue one immutable revision; supersede an unpublished one of `key`.

        One native hook used to leave ~13 revisions on the bus (claim, every
        handler's select/start/finish), each a full projection, although every
        consumer keeps only the newest revision per invocation. A pending row
        with the same key is deleted in the same transaction and replaced by a
        NEW sequence, so revisions stay monotonic and a row already in flight
        is simply superseded (its late delete is a no-op). Unsettled work waits
        for `debounce` seconds of quiet, never longer than `max_delay` from its
        first unpublished change; settled work is due at once.
        """
        now = self.clock()
        deadline = now + self.max_delay
        if key is not None:
            prior = db.execute("SELECT MIN(deadline) FROM observation_outbox WHERE coalesce_key=?", (key,)).fetchone()[0]
            if prior is not None:
                deadline = min(deadline, prior)
            db.execute("DELETE FROM observation_outbox WHERE coalesce_key=?", (key,))
        due = now if settled or not self.debounce else min(deadline, now + self.debounce)
        cur = db.execute("INSERT INTO observation_outbox(created_at,coalesce_key,due_at,deadline) VALUES(?,?,?,?)",
                         (at, key, due, deadline))
        sequence = cur.lastrowid
        fact = envelope(self.hub_id, sequence, ce_type, data, at)
        db.execute("UPDATE observation_outbox SET event_id=?,envelope=? WHERE sequence=?", (fact["id"], serialize(fact), sequence))
        return sequence

    def _observe(self, db: sqlite3.Connection, iid: str, at: str, *, backfill: bool = False) -> None:
        # Read using the SAME transaction as the receipt mutation. A process
        # crash can leave both committed or neither, never a missing fact.
        item = dict(db.execute("SELECT * FROM invocations WHERE invocation_id=?", (iid,)).fetchone())
        referenced_project = item.pop("referenced_project", None)
        looked = item.pop("referenced_project_looked", 0)
        if item.pop("attribution_pending", 0):
            return
        # Preserve legacy invocation shape and previously saved outbox bytes.
        if item.get("project") is None and item.get("project_kind") is None:
            item.pop("project", None)
            item.pop("project_kind", None)
        item.pop("selection_open", None)
        item.pop("selection_incomplete", None)
        item["executions"] = [execution_row(r) for r in db.execute("SELECT * FROM executions WHERE invocation_id=? ORDER BY selected_at,handler_id", (iid,))]
        timeline = db.execute("SELECT sequence,handler_id,status,reason,at FROM receipt_events WHERE invocation_id=? ORDER BY sequence DESC LIMIT ?", (iid, MAX_TIMELINE)).fetchall()
        item["timeline"] = [dict(r) for r in reversed(timeline)]
        item["timeline_total"] = db.execute("SELECT COUNT(*) FROM receipt_events WHERE invocation_id=?", (iid,)).fetchone()[0]
        item["timeline_truncated"] = item["timeline_total"] > len(timeline)
        data = {"invocation": item, **({"project": referenced_project} if looked else {}),
                **({"backfill": True} if backfill else {})}
        settled = item["status"] != "received" and not any(
            execution["status"] in PENDING_EXECUTION for execution in item["executions"])
        sequence = self._enqueue(db, INVOCATION_TYPE, data, at, key="invocation:" + iid, settled=settled)
        db.execute("INSERT INTO observation_revisions(invocation_id,sequence) VALUES(?,?) ON CONFLICT(invocation_id) DO UPDATE SET sequence=excluded.sequence", (iid, sequence))

    def observe_snapshot(self, snapshot: dict, *, heartbeat: bool = False) -> int:
        snapshot = snapshot_projection(snapshot)
        at = snapshot["generated_at"]
        key = "heartbeat" if heartbeat else "snapshot"
        if heartbeat:
            snapshot = {key: value for key, value in snapshot.items() if key in HEARTBEAT_KEYS}
        with self.connect() as db:
            # A newer snapshot or heartbeat makes an unpublished one of the same
            # kind worthless; after a broker outage only the latest goes out.
            return self._enqueue(db, SNAPSHOT_TYPE, {key: snapshot, "expires_at": expires_at(at)}, at,
                                 key="system:" + key)

    def backfill(self, limit: int = 50) -> int:
        """Latest old projections, in bounded resumable transactions.

        A concurrent new mutation also creates the marker, so old state can
        never overwrite its newer projection. Pruning cannot delete pending
        facts because the outbox deliberately has no invocation foreign key.
        """
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT i.invocation_id FROM invocations i
                LEFT JOIN observation_revisions r USING(invocation_id)
                WHERE r.invocation_id IS NULL ORDER BY i.received_at DESC,i.invocation_id
                LIMIT ?""", (min(max(limit, 1), 200),)).fetchall()
            for row in rows:
                self._observe(db, row[0], now_iso(), backfill=True)
            return len(rows)

    def pending_observations(self, limit: int = 20) -> list[dict]:
        with self.reader() as db:
            return [dict(row) for row in db.execute("SELECT * FROM observation_outbox ORDER BY sequence LIMIT ?", (min(max(limit, 1), 200),))]

    def due_observations(self, limit: int = 20) -> list[dict]:
        """Pending rows whose debounce has elapsed; pre-v3 rows are always due."""
        with self.reader() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM observation_outbox WHERE due_at IS NULL OR due_at<=? ORDER BY sequence LIMIT ?",
                (self.clock(), min(max(limit, 1), 200)))]

    def next_due_in(self) -> float | None:
        """Seconds until the earliest pending row is due; None when none is pending."""
        with self.reader() as db:
            row = db.execute("SELECT COUNT(*), MIN(COALESCE(due_at, 0)) FROM observation_outbox").fetchone()
        if not row[0]:
            return None
        return max(row[1] - self.clock(), 0.0)

    def observation_sent(self, sequence: int) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM observation_outbox WHERE sequence=?", (sequence,))
            for key, value in (("last_acked_sequence", str(sequence)), ("last_acked_at", now_iso())):
                db.execute("INSERT INTO observation_metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def observation_failed(self, sequence: int, reason: str) -> None:
        # Exception class/reason token only; never exception messages carrying
        # server replies, payloads, endpoints or credentials.
        with self.connect() as db:
            db.execute("UPDATE observation_outbox SET attempts=attempts+1,last_error=? WHERE sequence=?", (reason, sequence))

    def observation_status(self) -> dict:
        with self.reader() as db:
            pending = db.execute("SELECT COUNT(*) FROM observation_outbox").fetchone()[0]
            metadata = dict(db.execute("SELECT key,value FROM observation_metadata"))
            error = db.execute("SELECT last_error FROM observation_outbox WHERE last_error IS NOT NULL ORDER BY sequence LIMIT 1").fetchone()
        return {"pending": pending, "last_acked_at": metadata.get("last_acked_at"),
                "last_acked_sequence": int(metadata["last_acked_sequence"]) if "last_acked_sequence" in metadata else None,
                "error": error[0] if error else None}

    def detail(self, iid: str) -> dict[str, Any] | None:
        with self.reader() as db:
            row = db.execute("SELECT * FROM invocations WHERE invocation_id=?", (iid,)).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["executions"] = [execution_row(r) for r in db.execute("SELECT * FROM executions WHERE invocation_id=? ORDER BY selected_at,handler_id", (iid,))]
            item["timeline"] = [dict(r) for r in db.execute("SELECT sequence,handler_id,status,reason,at FROM receipt_events WHERE invocation_id=? ORDER BY sequence", (iid,))]
            return item

    def history(self, *, cli: str = "", native: str = "", handler: str = "",
                status: str = "", limit: int = 100, offset: int = 0) -> dict[str, Any]:
        limit, offset = min(max(int(limit), 1), 500), max(int(offset), 0)
        where, params = [], []
        for name, val in (("cli", cli), ("native", native)):
            if val:
                where.append(f"i.{name}=?")
                params.append(val)
        execution_filters = []
        if handler:
            execution_filters.append("e.handler_id=?")
            params.append(handler)
        if status == "deduplicated":
            where.append("i.deduplicated>0")
        elif status:
            execution_filters.append("e.status=?")
            params.append(status)
        if execution_filters:
            where.append("EXISTS (SELECT 1 FROM executions e WHERE e.invocation_id=i.invocation_id AND " + " AND ".join(execution_filters) + ")")
        clause = " WHERE " + " AND ".join(where) if where else ""
        with self.reader() as db:
            total = db.execute("SELECT COUNT(*) FROM invocations i" + clause, params).fetchone()[0]
            rows = db.execute("SELECT i.* FROM invocations i" + clause + " ORDER BY received_at DESC,invocation_id DESC LIMIT ? OFFSET ?", [*params, limit, offset]).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                item["executions"] = [execution_row(r) for r in db.execute("SELECT * FROM executions WHERE invocation_id=? ORDER BY selected_at,handler_id", (item["invocation_id"],))]
                items.append(item)
        return {"items": items, "total": total, "limit": limit, "offset": offset,
                "next_offset": offset + limit if offset + limit < total else None}

    def summary(self) -> dict[str, Any]:
        with self.reader() as db:
            totals = dict(db.execute("SELECT status,COUNT(*) FROM invocations GROUP BY status").fetchall())
            counts = [dict(r) for r in db.execute("""SELECT cli,native,COUNT(*) AS invocations,
                MAX(received_at) AS last_received_at,SUM(deduplicated) AS deduplicated,
                SUM(status='failed') AS failed,SUM(status='interrupted') AS interrupted
                FROM invocations GROUP BY cli,native""")]
            executions = [dict(r) for r in db.execute("""SELECT e.handler_id,i.cli,e.status,COUNT(*) AS count,
                MAX(COALESCE(e.finished_at,e.started_at,e.selected_at)) AS last_at,
                AVG(e.duration_ms) AS mean_duration_ms
                FROM executions e JOIN invocations i USING(invocation_id)
                GROUP BY e.handler_id,i.cli,e.status""")]
            first = db.execute("SELECT MIN(received_at) FROM invocations").fetchone()[0]
        return {"totals": totals, "native_activity": counts, "handler_activity": executions,
                "observed_since": first}

    def prune(self, *, days: int = 30, max_invocations: int = 100000) -> None:
        before = datetime.fromtimestamp(time.time() - days * 86400, timezone.utc).isoformat().replace("+00:00", "Z")
        with self.connect() as db:
            eligible = "status!='received' AND selection_open=0 AND NOT EXISTS (SELECT 1 FROM recovery_holds h WHERE h.invocation_id=invocations.invocation_id) AND NOT EXISTS (SELECT 1 FROM executions e WHERE e.invocation_id=invocations.invocation_id AND e.status IN ('selected','started'))"
            db.execute(f"DELETE FROM invocations WHERE received_at<? AND {eligible}", (before,))
            db.execute(f"""DELETE FROM invocations WHERE invocation_id IN (
                SELECT invocation_id FROM invocations WHERE {eligible}
                ORDER BY received_at DESC LIMIT -1 OFFSET ?)""", (max_invocations,))
