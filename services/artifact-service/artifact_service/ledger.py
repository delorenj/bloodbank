"""The service's one durable state: a sqlite file with the ledger, the location heads, the
transactional outbox and the dead-letter table (AD-10, AD-11, AD-12).

One transaction per command commit: the ledger row, the outbox row (the fact), the location
head and the dead-letter row land together or not at all. Rows never hold inline bytes or the
share token: a share location is keyed by ``share_token_sha256`` (AD-19).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path

__all__ = ["ABANDONED", "Ledger", "default_path", "fake_storage_path", "read_dead_letters", "read_snapshot"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger (
    command_id      TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL,
    artifact_id     TEXT,
    state           TEXT NOT NULL,
    final           INTEGER NOT NULL,
    reply_json      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_idempotency_key ON ledger(idempotency_key, state);
CREATE TABLE IF NOT EXISTS location (
    location          TEXT PRIMARY KEY,
    artifact_id       TEXT NOT NULL,
    head_key          TEXT NOT NULL,
    head_meta_sha256  TEXT NOT NULL,
    watermark         TEXT NOT NULL,
    deleted           INTEGER NOT NULL DEFAULT 0,
    share_token_sha256 TEXT,
    head_seq          INTEGER,
    head_fact_id      TEXT,
    slug              TEXT,
    project_name      TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
    event_id      TEXT PRIMARY KEY,
    command_id    TEXT NOT NULL,
    envelope_json TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    published_at  TEXT
);
CREATE TABLE IF NOT EXISTS video_token (
    name        TEXT PRIMARY KEY,
    token       TEXT NOT NULL,
    basis       TEXT NOT NULL,
    command_id  TEXT NOT NULL,
    decided_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS video_token_override (
    command_id  TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    sent_token  TEXT NOT NULL,
    kept_token  TEXT NOT NULL,
    decided_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS purge_queue (
    command_id  TEXT NOT NULL,
    url         TEXT NOT NULL,
    queued_at   TEXT NOT NULL,
    PRIMARY KEY (command_id, url)
);
CREATE TABLE IF NOT EXISTS dead_letter (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    command_id      TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    artifact_id     TEXT,
    error_code      TEXT NOT NULL,
    error           TEXT NOT NULL,
    deliveries      INTEGER NOT NULL,
    created_at      TEXT NOT NULL
);
"""

ABANDONED = "abandoned"  # DW-22: the terminal fate of a retryable ``failed`` row nobody can rescue

_LOCATION_COLUMNS = (
    "location",
    "artifact_id",
    "head_key",
    "head_meta_sha256",
    "watermark",
    "deleted",
    "share_token_sha256",
    "head_seq",
    "head_fact_id",
    "slug",
    "project_name",
)
_OPTIONAL_LOCATION_COLUMNS = ("head_seq", "head_fact_id", "slug", "project_name")  # absent from a row means NULL


def default_path() -> Path:
    """``~/.local/state/artifact-service/state.sqlite3`` (resolved at call time)."""
    return Path(os.path.expanduser("~/.local/state/artifact-service/state.sqlite3"))


def fake_storage_path() -> Path:
    """The state file used with the in-memory fake storage (story 1.3): a sibling of the real
    ledger, so the real ledger never holds a ``published`` row for bytes nobody stored."""
    return default_path().with_name("fake-storage.sqlite3")


_DEAD_LETTER_KEYS = (
    "id", "command_id", "idempotency_key", "artifact_id", "error_code", "error", "deliveries",
    "created_at",
)


def _count_rows(db: sqlite3.Connection) -> dict:
    """The one counting query behind ``Ledger.counts`` and ``read_snapshot``."""
    states = {
        state: n
        for state, n in db.execute("SELECT state, COUNT(*) FROM ledger GROUP BY state ORDER BY state")
    }
    (pending,) = db.execute("SELECT COUNT(*) FROM outbox WHERE published_at IS NULL").fetchone()
    (published,) = db.execute("SELECT COUNT(*) FROM outbox WHERE published_at IS NOT NULL").fetchone()
    (dead,) = db.execute("SELECT COUNT(*) FROM dead_letter").fetchone()
    (locations,) = db.execute("SELECT COUNT(*) FROM location").fetchone()
    return {
        "ledger": states,
        "outbox_pending": pending,
        "outbox_published": published,
        "dead_letters": dead,
        "locations": locations,
    }


def _open_readonly(path: str | os.PathLike) -> sqlite3.Connection | None:
    target = Path(path)
    if not target.is_file():
        return None
    db = sqlite3.connect(f"{target.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    db.execute("PRAGMA query_only=ON")
    return db


def read_snapshot(path: str | os.PathLike) -> dict | None:
    """Counts by state, outbox pending/published, dead letters and locations, read through a
    ``mode=ro`` connection. None when the file does not exist (nothing is created)."""
    db = _open_readonly(path)
    if db is None:
        return None
    try:
        return _count_rows(db)
    finally:
        db.close()


def read_dead_letters(path: str | os.PathLike) -> list[dict] | None:
    """Dead-letter rows (ids and error only), read-only. None when the file does not exist."""
    db = _open_readonly(path)
    if db is None:
        return None
    try:
        cur = db.execute(f"SELECT {', '.join(_DEAD_LETTER_KEYS)} FROM dead_letter ORDER BY id")
        return [dict(zip(_DEAD_LETTER_KEYS, row)) for row in cur.fetchall()]
    finally:
        db.close()


def _reply_event_ids(reply_json: str) -> list[str]:
    """``data.event_ids`` of a stored reply envelope (empty when absent or unreadable)."""
    try:
        ids = json.loads(reply_json)["data"]["event_ids"]
    except (ValueError, KeyError, TypeError):
        return []
    return [i for i in ids if isinstance(i, str)] if isinstance(ids, list) else []


class Ledger:
    """sqlite-backed ledger. Thread-safe: every operation runs under one lock."""

    def __init__(self, path: str | os.PathLike | None = None) -> None:
        self.path = Path(path) if path is not None else default_path()
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        # Create the file 0600 before sqlite touches it; -wal/-shm inherit the db file's mode.
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        os.chmod(self.path, 0o600)
        self._lock = threading.RLock()
        # isolation_level=None: autocommit, so BEGIN IMMEDIATE / COMMIT are ours to place.
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(_SCHEMA)
        self._migrate()
        self._secure()

    # ------------------------------------------------------------------ housekeeping

    def _migrate(self) -> None:
        """Additive column upgrades for a ledger created by an older build (the live file)."""
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(location)")}
        if "head_seq" not in columns:  # AD-12: the stream sequence of the command at the head
            self._db.execute("ALTER TABLE location ADD COLUMN head_seq INTEGER")
        if "head_fact_id" not in columns:  # epic 3 gate: the fact a video head answers a duplicate with
            self._db.execute("ALTER TABLE location ADD COLUMN head_fact_id TEXT")
        if "slug" not in columns:  # DW-40/41: the project the location's artifact_id is made of
            self._db.execute("ALTER TABLE location ADD COLUMN slug TEXT")
        if "project_name" not in columns:
            self._db.execute("ALTER TABLE location ADD COLUMN project_name TEXT")
        self._backfill_identity()

    def _backfill_identity(self) -> None:
        """Give a location row written before the identity columns its slug and project name, read from the
        facts the outbox holds (a fact names its artifact_id, slug and project name). A row no fact names
        stays NULL: its identity is then the sending command's, exactly as before."""
        todo = self._db.execute(
            "SELECT location, artifact_id FROM location WHERE slug IS NULL OR project_name IS NULL"
        ).fetchall()
        if not todo:
            return
        identity: dict[str, tuple[str, str]] = {}
        for (envelope_json,) in self._db.execute("SELECT envelope_json FROM outbox ORDER BY created_at"):
            try:
                data = json.loads(envelope_json)["data"]
                identity[data["artifact"]["artifact_id"]] = (data["project"]["slug"], data["project"]["name"])
            except (ValueError, KeyError, TypeError):
                continue
        for location, artifact_id in todo:
            found = identity.get(artifact_id)
            if found:
                self._db.execute(
                    "UPDATE location SET slug = ?, project_name = ? WHERE location = ?", (*found, location)
                )

    def _secure(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{self.path}{suffix}")
            if target.exists():
                os.chmod(target, 0o600)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ------------------------------------------------------------------ reads

    def row(self, command_id: str) -> dict | None:
        with self._lock:
            cur = self._db.execute(
                "SELECT command_id, idempotency_key, artifact_id, state, final, reply_json, "
                "updated_at FROM ledger WHERE command_id = ?",
                (command_id,),
            )
            found = cur.fetchone()
        if found is None:
            return None
        keys = ("command_id", "idempotency_key", "artifact_id", "state", "final", "reply_json", "updated_at")
        return dict(zip(keys, found))

    def final_reply(self, command_id: str) -> str | None:
        """The stored reply of a FINAL row (published|duplicate|superseded|rejected), else None.
        A ``failed`` row is not final: a resend re-runs the pipeline (AD-7). An ``abandoned`` row (DW-22)
        is final for counting but answers nothing: a resend that still arrives re-runs the pipeline too."""
        found = self.row(command_id)
        if found is not None and found["final"] and found["state"] != ABANDONED:
            return found["reply_json"]
        return None

    def head(self, location: str) -> dict | None:
        with self._lock:
            cur = self._db.execute(
                f"SELECT {', '.join(_LOCATION_COLUMNS)} FROM location WHERE location = ?",
                (location,),
            )
            found = cur.fetchone()
        return dict(zip(_LOCATION_COLUMNS, found)) if found else None

    def fact_by_key(self, idempotency_key: str) -> str | None:
        """The fact (envelope JSON) of the newest ``published`` command with this idempotency key,
        else None. A video's fact id covers its OUTPUTS, so it cannot be derived from the key, and two
        keys can yield one fact id (a renamed source, another encode mode): the outbox keeps only the
        FIRST command's row for that id. So the fact is found through the command's own reply
        (``data.event_ids``), never by joining the outbox on the command."""
        with self._lock:
            rows = self._db.execute(
                "SELECT reply_json FROM ledger WHERE idempotency_key = ? AND state = 'published' "
                "ORDER BY updated_at DESC, rowid DESC",
                (idempotency_key,),
            ).fetchall()
            for (reply_json,) in rows:
                for event_id in _reply_event_ids(reply_json):
                    found = self._db.execute(
                        "SELECT envelope_json FROM outbox WHERE event_id = ?", (event_id,)
                    ).fetchone()
                    if found:
                        return found[0]
        return None

    def outbox_envelope(self, event_id: str) -> str | None:
        """The fact (envelope JSON) the outbox holds under ``event_id``, else None."""
        with self._lock:
            found = self._db.execute(
                "SELECT envelope_json FROM outbox WHERE event_id = ?", (event_id,)
            ).fetchone()
        return found[0] if found else None

    def video_token(self, name: str) -> str | None:
        """The token the service bound to a video name (story 3.3), else None."""
        with self._lock:
            found = self._db.execute("SELECT token FROM video_token WHERE name = ?", (name,)).fetchone()
        return found[0] if found else None

    def token_overrides(self) -> list[dict]:
        """Every command whose sent token the service replaced with the name's own, oldest first."""
        keys = ("command_id", "name", "sent_token", "kept_token", "decided_at")
        with self._lock:
            cur = self._db.execute(
                f"SELECT {', '.join(keys)} FROM video_token_override ORDER BY decided_at, rowid"
            )
            return [dict(zip(keys, row)) for row in cur.fetchall()]

    def pending_outbox(self, limit: int = 100) -> list[tuple[str, str, str]]:
        """``(event_id, command_id, envelope_json)`` of facts not yet acknowledged by the bus."""
        with self._lock:
            cur = self._db.execute(
                "SELECT event_id, command_id, envelope_json FROM outbox "
                "WHERE published_at IS NULL ORDER BY created_at, rowid LIMIT ?",
                (limit,),
            )
            return list(cur.fetchall())

    def queued_purges(self, command_id: str) -> list[str]:
        """The edge URLs a delete command still has to purge, oldest first (story 5.3). They are
        queued before the first object is deleted, so a redelivery after a failed purge finds them."""
        with self._lock:
            cur = self._db.execute(
                "SELECT url FROM purge_queue WHERE command_id = ? ORDER BY rowid", (command_id,)
            )
            return [row[0] for row in cur.fetchall()]

    def dead_letters(self) -> list[dict]:
        with self._lock:
            cur = self._db.execute(
                f"SELECT {', '.join(_DEAD_LETTER_KEYS)} FROM dead_letter ORDER BY id"
            )
            return [dict(zip(_DEAD_LETTER_KEYS, r)) for r in cur.fetchall()]

    def last_success_time(self) -> str | None:
        """Newest ``updated_at`` over ``published`` / ``duplicate`` rows (seeds the last-success
        gauge, so a restart does not look like a stall). None when there is none."""
        with self._lock:
            (found,) = self._db.execute(
                "SELECT MAX(updated_at) FROM ledger WHERE state IN ('published', 'duplicate', 'deleted')"
            ).fetchone()
        return found

    def counts(self) -> dict:
        """Counts by state, outbox pending/published, dead letters and locations."""
        with self._lock:
            return _count_rows(self._db)

    # ------------------------------------------------------------------ writes

    def commit(
        self,
        *,
        command_id: str,
        idempotency_key: str,
        artifact_id: str | None,
        state: str,
        final: bool,
        reply_json: str,
        now: str,
        outbox: dict | None = None,
        location: dict | None = None,
        dead_letter: dict | None = None,
    ) -> bool:
        """One transaction: ledger upsert + optional outbox insert-or-ignore + optional location
        upsert + optional dead-letter insert.

        Returns False (and writes nothing) when the command already has a FINAL row: a final
        row is never overwritten, the caller answers from it instead. Any exception rolls the
        whole transaction back.
        """
        with self._lock:
            db = self._db
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute(
                    "SELECT final, state FROM ledger WHERE command_id = ?", (command_id,)
                ).fetchone()
                if existing is not None and existing[0] and existing[1] != ABANDONED:
                    db.execute("ROLLBACK")
                    return False
                db.execute(
                    "INSERT INTO ledger(command_id, idempotency_key, artifact_id, state, final, "
                    "reply_json, updated_at) VALUES(?,?,?,?,?,?,?) "
                    "ON CONFLICT(command_id) DO UPDATE SET idempotency_key=excluded.idempotency_key, "
                    "artifact_id=excluded.artifact_id, state=excluded.state, final=excluded.final, "
                    "reply_json=excluded.reply_json, updated_at=excluded.updated_at",
                    (command_id, idempotency_key, artifact_id, state, 1 if final else 0, reply_json, now),
                )
                if outbox is not None:
                    db.execute(
                        "INSERT OR IGNORE INTO outbox(event_id, command_id, envelope_json, created_at) "
                        "VALUES(?,?,?,?)",
                        (outbox["event_id"], command_id, outbox["envelope_json"], now),
                    )
                if location is not None:
                    values = tuple(
                        location.get(column) if column in _OPTIONAL_LOCATION_COLUMNS else location[column]
                        for column in _LOCATION_COLUMNS
                    )
                    db.execute(
                        "INSERT INTO location(location, artifact_id, head_key, head_meta_sha256, "
                        "watermark, deleted, share_token_sha256, head_seq, head_fact_id, slug, project_name) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(location) DO UPDATE SET artifact_id=excluded.artifact_id, "
                        "head_key=excluded.head_key, head_meta_sha256=excluded.head_meta_sha256, "
                        "watermark=excluded.watermark, deleted=excluded.deleted, "
                        "share_token_sha256=excluded.share_token_sha256, "
                        "head_seq=MAX(COALESCE(location.head_seq, 0), COALESCE(excluded.head_seq, 0)), "
                        "head_fact_id=excluded.head_fact_id, "
                        "slug=COALESCE(excluded.slug, location.slug), "
                        "project_name=COALESCE(excluded.project_name, location.project_name)",
                        values,
                    )
                if dead_letter is not None:
                    db.execute(
                        "INSERT INTO dead_letter(command_id, idempotency_key, artifact_id, "
                        "error_code, error, deliveries, created_at) VALUES(?,?,?,?,?,?,?)",
                        (
                            dead_letter["command_id"],
                            dead_letter["idempotency_key"],
                            dead_letter.get("artifact_id"),
                            dead_letter["error_code"],
                            dead_letter["error"],
                            dead_letter["deliveries"],
                            now,
                        ),
                    )
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            self._secure()
            return True

    def bind_video_token(self, name: str, token: str, basis: str, command_id: str, now: str) -> tuple[str, bool]:
        """Bind ``name`` to ``token`` unless it is already bound, then read the binding back: the
        bound token is final (token authority, story 3.3). Returns ``(token, created)``."""
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO video_token(name, token, basis, command_id, decided_at) "
                "VALUES(?,?,?,?,?)",
                (name, token, basis, command_id, now),
            )
            created = cur.rowcount > 0
            (bound,) = self._db.execute("SELECT token FROM video_token WHERE name = ?", (name,)).fetchone()
        return bound, created

    def release_video_token(self, name: str, command_id: str) -> None:
        """Drop the binding ``command_id`` made for ``name`` (its command was refused before any
        object was written, so the name must stay free to take another token)."""
        with self._lock:
            self._db.execute("DELETE FROM video_token WHERE name = ? AND command_id = ?", (name, command_id))

    def release_stale_video_token(self, name: str, token: str) -> bool:
        """Drop ``name``'s binding when it still holds ``token`` (the caller found nothing stored
        under that token: a delete outside the service, or a first publish refused after it bound).
        Keyed by the token, so a binding another command has just replaced is never dropped.
        Returns True when a row was removed."""
        with self._lock:
            cur = self._db.execute("DELETE FROM video_token WHERE name = ? AND token = ?", (name, token))
            return cur.rowcount > 0

    def record_token_override(
        self, command_id: str, name: str, sent_token: str, kept_token: str, now: str
    ) -> None:
        """Record that the service kept ``kept_token`` for a command that sent ``sent_token``."""
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO video_token_override(command_id, name, sent_token, kept_token, decided_at) "
                "VALUES(?,?,?,?,?)",
                (command_id, name, sent_token, kept_token, now),
            )

    def queue_purge(self, command_id: str, urls: list[str], now: str) -> None:
        """Durably queue ``urls`` for ``command_id`` (insert-or-ignore: a redelivery re-queues
        nothing it already holds)."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.executemany(
                    "INSERT OR IGNORE INTO purge_queue(command_id, url, queued_at) VALUES(?,?,?)",
                    [(command_id, url, now) for url in urls],
                )
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def clear_purges(self, command_id: str) -> None:
        """Drop a command's queued URLs once the edge purge succeeded."""
        with self._lock:
            self._db.execute("DELETE FROM purge_queue WHERE command_id = ?", (command_id,))

    def release_video_name(self, name: str) -> bool:
        """Drop ``name``'s video-token binding whatever command made it (a delete took the page
        down, so the name is free to take a new token). Returns True when a row was removed."""
        with self._lock:
            cur = self._db.execute("DELETE FROM video_token WHERE name = ?", (name,))
            return cur.rowcount > 0

    def mark_published(self, event_id: str, now: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE outbox SET published_at = ? WHERE event_id = ? AND published_at IS NULL",
                (now, event_id),
            )

    def abandon_stale(self, older_than: str) -> list[str]:
        """DW-22: give a retryable ``failed`` row nobody can rescue a terminal fate. A row still ``failed``
        and not updated since ``older_than`` (an ISO time) becomes ``abandoned`` and final: its stored reply
        stays for the record, it stops counting as non-final, and a resend that still arrives re-runs the
        pipeline anyway (``final_reply`` and ``commit`` both treat it as open). Returns the command ids."""
        with self._lock:
            found = [
                row[0]
                for row in self._db.execute(
                    "SELECT command_id FROM ledger WHERE final = 0 AND state = 'failed' AND updated_at < ? "
                    "ORDER BY updated_at",
                    (older_than,),
                )
            ]
            for command_id in found:
                self._db.execute(
                    "UPDATE ledger SET state = ?, final = 1 WHERE command_id = ? AND final = 0 AND state = 'failed'",
                    (ABANDONED, command_id),
                )
            return found

    def tombstone(self, location: str) -> bool:
        """Mark a location deleted (AD-17) so the same content republished later is applied,
        not answered ``duplicate``. Returns False when the location is unknown."""
        with self._lock:
            cur = self._db.execute("UPDATE location SET deleted = 1 WHERE location = ?", (location,))
            return cur.rowcount > 0
