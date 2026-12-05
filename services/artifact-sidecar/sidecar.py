"""Sidecar core: state, capture pipeline, command outbox and command construction.

The sidecar is a PRODUCER of the artifact.create command (story 5.2). Every
attributed capture becomes one durable outbox row holding a validated
`bloodbank.project.artifact.create` command (audience private, origin.tool
artifact-sidecar, causationid = the source agent event id). It never emits
`bloodbank.project.artifact.created` any more.

Durability model (restart-safe at every step):

  1. Bytes are written to the content-addressed store FIRST (fsync +
     link-based no-clobber). A command is never built for bytes that are
     not already durable.
  2. The artifact state row AND the outbox row are committed in ONE sqlite
     transaction (with the processed-source-event ledger row). A crash can
     never strand an artifact row whose command was never enqueued: either
     both exist or neither.
  3. Sending is the outbox's job ONLY. A row is "awaiting" (reply_state NULL)
     until the artifact-service's terminal reply lands; a send that the
     transport accepted is NOT a published artifact. The resend is the status
     query (AD-13): the service answers a resend of a final command_id from
     its ledger. After OUTBOX_MAX_ATTEMPTS sends without a terminal reply the
     row is a visible hold (`exhausted`: nonzero `--status`, parity counts
     it, `--retry-outbox` re-arms it).
  4. Terminal states: published | duplicate | superseded (the service's
     replies), rejected (permanent, visible), deduped (not sent: the agent's
     own publish.py already carries these bytes), legacy (a pre-5.2 `created`
     row, never sent now). A `failed` reply keeps the row awaiting.

Idempotency:

  - Same logical artifact + same bytes at head => duplicate, ack, no command.
  - Same logical artifact + new bytes => revision+1, new command; the command
    name is stable per (slug, logical_path), so the service supersedes the
    same location.
  - Processed-source ledger keyed (artifact_id, source_event_id): a replayed
    OLD source event after a newer revision exists is a no-op (the ledger
    hits before the head comparison), so replay can never create a reverted
    revision from stale bytes.
  - command_id is a uuid4 minted ONCE at enqueue; it is the envelope id, the
    Nats-Msg-Id and identical on every resend.

The command is validated (core.validate.validate_envelope: schema + contract)
BEFORE it enters the outbox, so nothing invalid can reach the bus. A command
over PROJECT_ARTIFACT_CREATE_MAX_BYTES is never sent (the sidecar does not
stage): the live path holds the capture, replay paths report an error.

Holds: attribution failures are durable rows keyed by a hold_id derived from
(source_event_id, logical_path, sha256) — identity keeps provenance; the same
bytes from two sources are two holds, not one overwritten record.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Awaitable, Callable

_HERE = Path(__file__).resolve().parent
_HOOKS = _HERE.parent / "agent-hooks"
for _p in (str(_HERE), str(_HOOKS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import discovery
from artifact_lib import (
    COMMAND_SUBJECT,
    COMMAND_TYPE,
    MAX_CAPTURE_BYTES,
    PUBLISHED_FACT_TYPE,
    MEDIA_TYPE_EXTENSIONS,
    PathViolation,
    ProjectRegistry,
    StoreError,
    TOOL_NAME,
    artifact_id_for,
    denied_path,
    get_blob,
    git_repo_identity,
    hold_id_for,
    is_hold_id,
    put_blob,
    safe_resolve_under_root,
)
from discovery import Candidate, Capture

# Imported by entrypoints with services/agent-hooks on sys.path: the repo's
# canonical validator and the command key/manifest formulas (schema-first, no
# local reimplementation). core.envelope.build_envelope cannot build a command
# whose ordering_key must exist before its contract check, so the command is
# hand-built (the pattern of bin/bb-emit) and validated in full.
from core.validate import (  # type: ignore[import-not-found]
    PROJECT_ARTIFACT_CREATE_MAX_BYTES,
    ContractViolation,
    project_artifact_create_idempotency_key,
    project_artifact_manifest_sha256,
    validate_envelope,
)

# Outbox retry contract: bounded attempts, exponential backoff base seconds.
# A row that exhausts attempts stays in the table (visible, nonzero status)
# and is re-armed only by the explicit `--retry-outbox` operator action.
OUTBOX_MAX_ATTEMPTS = 20
OUTBOX_BACKOFF_BASE_S = 2.0
# A resend after a PubAck waits at least this long for the service's reply:
# longer than the 120 s JetStream duplicate window (default).
DEFAULT_REPLY_WAIT_S = 150.0
# How long a publish.py sha is remembered for the dedupe check.
PUBLISH_SHA_RETENTION_S = 86400.0
COMMAND_TOO_LARGE_REASON = (
    "capture too large for an inline command (the sidecar does not stage)"
)
# Terminal reply_state values (reply_state NULL == awaiting a terminal reply).
REPLY_TERMINAL_OK = ("published", "duplicate", "superseded")


class SidecarError(RuntimeError):
    """Internal sidecar failure (state/store inconsistency)."""


# ---------------------------------------------------------------------------
# State store (sqlite)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT NOT NULL,
    project_slug TEXT NOT NULL,
    logical_path TEXT NOT NULL,
    revision INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    media_type TEXT NOT NULL,
    title TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    published_event_id TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (artifact_id, revision)
);
CREATE TABLE IF NOT EXISTS processed_sources (
    artifact_id TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    revision INTEGER NOT NULL,
    processed_at TEXT NOT NULL,
    PRIMARY KEY (artifact_id, source_event_id)
);
CREATE TABLE IF NOT EXISTS holds (
    hold_id TEXT PRIMARY KEY,
    record_json TEXT NOT NULL,
    held_at TEXT NOT NULL,
    resolution TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
    outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    artifact_id TEXT,
    revision INTEGER,
    envelope_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL,
    last_error TEXT,
    published_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_pending
    ON outbox(published_at, next_attempt_at);
CREATE TABLE IF NOT EXISTS publish_shas (
    sha256 TEXT PRIMARY KEY,
    seen_at REAL NOT NULL,
    source TEXT NOT NULL
);
"""

# Story 5.2 additions to the outbox, applied in place to an existing db.
_OUTBOX_NEW_COLUMNS = (
    ("command_id", "TEXT"),
    ("reply_state", "TEXT"),
    ("replied_at", "TEXT"),
    ("fact_id", "TEXT"),
)

# An outbox row is AWAITING when no terminal reply landed. A plain event row
# (no command_id; the generic precedent kept for event producers) is awaiting
# until its publish was accepted; a command row stays awaiting after a send
# until the service's reply arrives.
_AWAITING = "reply_state IS NULL AND (command_id IS NOT NULL OR published_at IS NULL)"
_OUTBOX_COLS = (
    "outbox_id, event_id, command_id, artifact_id, revision, envelope_json, "
    "created_at, attempts, last_error, published_at, next_attempt_at"
)


def _backoff_s(attempts: int) -> float:
    """Exponential backoff (2^(attempts-1) * base, capped 1h)."""
    return min(OUTBOX_BACKOFF_BASE_S * (2 ** max(0, attempts - 1)), 3600.0)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class SidecarState:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.db_path)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(_SCHEMA)
        self._db.commit()
        self._migrate_outbox()
        # Private by default: artifact titles/paths and hold records live here.
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _migrate_outbox(self) -> None:
        """Idempotent in-place migration (story 5.2).

        Adds the command columns when absent. Rows that predate them are
        pre-5.2 `created` envelopes: they were already published, or are
        never published now, so they become reply_state `legacy`. This runs
        only when the columns are first added (the first open after the
        upgrade); a later plain event row is not touched.
        """
        # One IMMEDIATE transaction (SQLite DDL is transactional): the column
        # adds and the legacy marking land together or not at all, and a
        # second opener (daemon + `--status`) waits, then sees the columns.
        self._db.commit()
        self._db.execute("BEGIN IMMEDIATE")
        try:
            have = {row["name"] for row in self._db.execute("PRAGMA table_info(outbox)")}
            added = False
            for name, decl in _OUTBOX_NEW_COLUMNS:
                if name not in have:
                    self._db.execute(f"ALTER TABLE outbox ADD COLUMN {name} {decl}")
                    added = True
            if added:
                self._db.execute(
                    "UPDATE outbox SET reply_state = 'legacy' "
                    "WHERE command_id IS NULL AND reply_state IS NULL"
                )
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_command ON outbox(command_id)"
            )
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "SidecarState":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- artifacts ---------------------------------------------------------

    def artifact_head(self, artifact_id: str) -> sqlite3.Row | None:
        cur = self._db.execute(
            "SELECT * FROM artifacts WHERE artifact_id = ? ORDER BY revision DESC LIMIT 1",
            (artifact_id,),
        )
        return cur.fetchone()

    def _processed_row(self, artifact_id: str, source_event_id: str) -> sqlite3.Row | None:
        cur = self._db.execute(
            "SELECT * FROM processed_sources WHERE artifact_id = ? AND source_event_id = ?",
            (artifact_id, source_event_id),
        )
        return cur.fetchone()

    def commit_artifact_and_outbox(
        self,
        artifact_row: dict[str, Any],
        source_event_id: str,
        event_id: str,
        envelope: dict[str, Any],
        *,
        command_id: str | None = None,
        first_due_in: float = 0.0,
    ) -> bool:
        """Atomically commit artifact head + processed ledger + outbox row.

        For a command row `event_id` is the command_id (the envelope id) and
        `first_due_in` delays the first send (the publish.py dedupe window).

        Returns False when the event was already enqueued (idempotent
        replay). Any failure rolls the whole transaction back: a crash can
        never leave an artifact row whose event was never enqueued, and can
        never enqueue an event for an artifact row that does not exist.
        """
        artifact_id = artifact_row["artifact_id"]
        revision = int(artifact_row["revision"])
        now = _now()
        try:
            self._db.execute("BEGIN IMMEDIATE")
            prior = self._db.execute(
                "SELECT 1 FROM outbox WHERE event_id = ?", (event_id,)
            ).fetchone()
            if prior is not None:
                self._db.execute("ROLLBACK")
                return False
            self._db.execute(
                """
                INSERT INTO artifacts (artifact_id, project_slug, logical_path, revision,
                                       sha256, media_type, title, source_event_id,
                                       published_event_id, created_at)
                VALUES (:artifact_id, :project_slug, :logical_path, :revision,
                        :sha256, :media_type, :title, :source_event_id,
                        NULL, :created_at)
                ON CONFLICT (artifact_id, revision) DO NOTHING
                """,
                artifact_row,
            )
            self._db.execute(
                """
                INSERT INTO processed_sources (artifact_id, source_event_id, sha256, revision, processed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (artifact_id, source_event_id) DO NOTHING
                """,
                (artifact_id, source_event_id, artifact_row["sha256"], revision, now),
            )
            self._db.execute(
                "INSERT INTO outbox (event_id, command_id, artifact_id, revision, envelope_json, "
                "created_at, next_attempt_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (event_id, command_id, artifact_id, revision,
                 json.dumps(envelope, ensure_ascii=False), now,
                 (time.time() + first_due_in) if first_due_in > 0 else 0.0),
            )
            self._db.execute("COMMIT")
            return True
        except sqlite3.IntegrityError:
            try:
                self._db.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            return False
        except Exception:
            try:
                self._db.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            raise

    def mark_published(self, artifact_id: str, revision: int, event_id: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE artifacts SET published_event_id = ? WHERE artifact_id = ? AND revision = ?",
                (event_id, artifact_id, revision),
            )

    # -- holds ---------------------------------------------------------------

    def add_hold(self, record: dict[str, Any]) -> None:
        record = dict(record)
        record.setdefault("held_at", _now())
        record["held_at"] = record.get("held_at") or _now()
        with self._db:
            self._db.execute(
                "INSERT INTO holds (hold_id, record_json, held_at, resolution) VALUES (?, ?, ?, NULL) "
                "ON CONFLICT (hold_id) DO NOTHING",
                (record["hold_id"], json.dumps(record, ensure_ascii=False), record["held_at"]),
            )

    def holds(self, include_resolved: bool = False) -> list[dict[str, Any]]:
        cur = self._db.execute("SELECT record_json, resolution FROM holds ORDER BY held_at")
        rows = []
        for row in cur.fetchall():
            record = json.loads(row["record_json"])
            record["resolution"] = row["resolution"]
            if row["resolution"] is None or include_resolved:
                rows.append(record)
        return rows

    def hold(self, hold_id: str) -> dict[str, Any] | None:
        cur = self._db.execute(
            "SELECT record_json, resolution FROM holds WHERE hold_id = ?", (hold_id,)
        )
        row = cur.fetchone()
        if row is None:
            return None
        record = json.loads(row["record_json"])
        record["resolution"] = row["resolution"]
        return record

    def resolve_hold(self, hold_id: str, slug: str, via: str | None = None) -> bool:
        resolution: dict[str, Any] = {"slug": slug, "resolved_at": _now()}
        if via:
            resolution["via"] = via
        with self._db:
            cur = self._db.execute("SELECT 1 FROM holds WHERE hold_id = ?", (hold_id,))
            if cur.fetchone() is None:
                return False
            self._db.execute(
                "UPDATE holds SET resolution = ? WHERE hold_id = ?",
                (json.dumps(resolution), hold_id),
            )
            return True

    def dismiss_hold(self, hold_id: str, reason: str) -> bool:
        """Close an unresolved hold WITHOUT publishing: it was never a deliverable.

        The record and its preserved bytes stay (nothing is deleted); the
        resolution says why, so --hold-show --all and audits can see it.
        publish_resolution refuses a dismissed hold.
        """
        resolution = {"dismissed": reason, "resolved_at": _now()}
        with self._db:
            cur = self._db.execute(
                "UPDATE holds SET resolution = ? WHERE hold_id = ? AND resolution IS NULL",
                (json.dumps(resolution), hold_id),
            )
            return cur.rowcount == 1

    # -- outbox --------------------------------------------------------------

    def enqueue(self, event_id: str, envelope: dict[str, Any], artifact_id: str | None = None, revision: int | None = None) -> bool:
        """Add to outbox; return False when event_id already enqueued (idempotent)."""
        with self._db:
            cur = self._db.execute("SELECT 1 FROM outbox WHERE event_id = ?", (event_id,))
            if cur.fetchone() is not None:
                return False
            self._db.execute(
                "INSERT INTO outbox (event_id, artifact_id, revision, envelope_json, created_at, next_attempt_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (event_id, artifact_id, revision, json.dumps(envelope, ensure_ascii=False), _now(), 0.0),
            )
            return True

    def due(self, max_attempts: int = OUTBOX_MAX_ATTEMPTS) -> list[dict[str, Any]]:
        """Awaiting rows whose backoff has elapsed and attempts remain."""
        cur = self._db.execute(
            f"SELECT {_OUTBOX_COLS} FROM outbox WHERE {_AWAITING} AND attempts < ? AND "
            "(next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY outbox_id",
            (max_attempts, time.time()),
        )
        return [dict(row) for row in cur.fetchall()]

    def pending(self, max_attempts: int = 10**9) -> list[dict[str, Any]]:
        """Every awaiting row regardless of backoff (status/CLI view)."""
        cur = self._db.execute(
            f"SELECT {_OUTBOX_COLS} FROM outbox WHERE {_AWAITING} AND attempts < ? "
            "ORDER BY outbox_id",
            (max_attempts,),
        )
        return [dict(row) for row in cur.fetchall()]

    def exhausted(self) -> list[dict[str, Any]]:
        """Awaiting rows that used every attempt: the visible hold on a missing reply."""
        cur = self._db.execute(
            f"SELECT {_OUTBOX_COLS} FROM outbox WHERE {_AWAITING} AND attempts >= ? "
            "ORDER BY outbox_id",
            (OUTBOX_MAX_ATTEMPTS,),
        )
        return [dict(row) for row in cur.fetchall()]

    def awaiting_commands(self) -> list[dict[str, Any]]:
        cur = self._db.execute(
            f"SELECT {_OUTBOX_COLS} FROM outbox WHERE {_AWAITING} AND command_id IS NOT NULL "
            "ORDER BY outbox_id"
        )
        return [dict(row) for row in cur.fetchall()]

    def rejected(self) -> list[dict[str, Any]]:
        return self._rows_in_state("rejected")

    def deduped(self) -> list[dict[str, Any]]:
        return self._rows_in_state("deduped")

    def _rows_in_state(self, state: str) -> list[dict[str, Any]]:
        cur = self._db.execute(
            f"SELECT {_OUTBOX_COLS}, reply_state, replied_at, fact_id FROM outbox "
            "WHERE reply_state = ? ORDER BY outbox_id",
            (state,),
        )
        return [dict(row) for row in cur.fetchall()]

    def record_attempt(self, outbox_id: int, error: str | None) -> None:
        """Bump attempts with exponential backoff (2^attempts * base, capped 1h)."""
        row = self._db.execute(
            "SELECT attempts FROM outbox WHERE outbox_id = ?", (outbox_id,)
        ).fetchone()
        attempts = (row["attempts"] if row else 0) + 1
        with self._db:
            self._db.execute(
                "UPDATE outbox SET attempts = ?, last_error = ?, next_attempt_at = ? WHERE outbox_id = ?",
                (attempts, error, time.time() + _backoff_s(attempts), outbox_id),
            )

    def record_send(
        self, outbox_id: int, ok: bool, error: str | None = None, wait_s: float = 0.0
    ) -> None:
        """Count one send of a command row.

        ok (the transport accepted it): the next resend is due in
        max(wait_s, backoff), so the service has time to reply, and the row
        stays AWAITING. Not ok: the error is recorded and the existing
        backoff applies. Every send counts as an attempt.
        """
        row = self._db.execute(
            "SELECT attempts FROM outbox WHERE outbox_id = ?", (outbox_id,)
        ).fetchone()
        attempts = (row["attempts"] if row else 0) + 1
        backoff = _backoff_s(attempts)
        with self._db:
            if ok:
                self._db.execute(
                    "UPDATE outbox SET attempts = ?, next_attempt_at = ?, "
                    "published_at = COALESCE(published_at, ?) "
                    "WHERE outbox_id = ? AND reply_state IS NULL",
                    (attempts, time.time() + max(wait_s, backoff), _now(), outbox_id),
                )
            else:
                self._db.execute(
                    "UPDATE outbox SET attempts = ?, last_error = ?, next_attempt_at = ? "
                    "WHERE outbox_id = ? AND reply_state IS NULL",
                    (attempts, error, time.time() + backoff, outbox_id),
                )

    def apply_reply(
        self,
        command_id: str,
        state: str,
        fact_id: str | None = None,
        error_code: str | None = None,
    ) -> bool:
        """Apply a service reply to the AWAITING row of `command_id`.

        published/duplicate/superseded close the row (fact_id = the first
        event id, stamped on the artifact head); rejected closes it visibly
        with the error code; failed keeps it awaiting and resends on the
        backoff; accepted (and anything unknown) is ignored. Returns True only
        when the row changed. A reply for a command_id that is not an awaiting
        row of THIS sidecar is ignored.
        """
        row = self._db.execute(
            "SELECT outbox_id, artifact_id, revision, attempts FROM outbox "
            "WHERE command_id = ? AND reply_state IS NULL",
            (command_id,),
        ).fetchone()
        if row is None:
            return False
        if state in REPLY_TERMINAL_OK:
            with self._db:
                self._db.execute(
                    "UPDATE outbox SET reply_state = ?, replied_at = ?, fact_id = ?, "
                    "last_error = NULL, next_attempt_at = NULL WHERE outbox_id = ?",
                    (state, _now(), fact_id, row["outbox_id"]),
                )
            if fact_id and row["artifact_id"]:
                self.mark_published(
                    str(row["artifact_id"]), int(row["revision"] or 1), fact_id
                )
            return True
        if state == "rejected":
            with self._db:
                self._db.execute(
                    "UPDATE outbox SET reply_state = 'rejected', replied_at = ?, "
                    "last_error = ?, next_attempt_at = NULL WHERE outbox_id = ?",
                    (_now(), error_code or "rejected", row["outbox_id"]),
                )
            return True
        if state == "failed":
            with self._db:
                self._db.execute(
                    "UPDATE outbox SET last_error = ?, next_attempt_at = ? WHERE outbox_id = ?",
                    (error_code or "failed",
                     time.time() + _backoff_s(max(1, int(row["attempts"]))), row["outbox_id"]),
                )
            return True
        return False

    def mark_deduped(self, outbox_id: int) -> None:
        with self._db:
            self._db.execute(
                "UPDATE outbox SET reply_state = 'deduped', replied_at = ?, "
                "next_attempt_at = NULL WHERE outbox_id = ? AND reply_state IS NULL",
                (_now(), outbox_id),
            )

    def mark_outbox_published(self, outbox_id: int) -> None:
        with self._db:
            self._db.execute(
                "UPDATE outbox SET published_at = ?, next_attempt_at = NULL WHERE outbox_id = ?",
                (_now(), outbox_id),
            )

    def _finish_publish(self, row: dict[str, Any]) -> None:
        """Mark a PLAIN event row published and stamp its artifact head."""
        self.mark_outbox_published(int(row["outbox_id"]))
        if row.get("artifact_id"):
            self.mark_published(
                str(row["artifact_id"]), int(row["revision"] or 1), str(row["event_id"])
            )

    def retry_exhausted(self) -> int:
        """Operator action: re-arm every exhausted row (attempts reset, backoff now)."""
        with self._db:
            cur = self._db.execute(
                f"UPDATE outbox SET attempts = 0, next_attempt_at = ? "
                f"WHERE {_AWAITING} AND attempts >= ?",
                (time.time(), OUTBOX_MAX_ATTEMPTS),
            )
            return cur.rowcount

    # -- publish.py dedupe feed -------------------------------------------------

    def record_publish_shas(self, shas: Any, source: str) -> int:
        """Remember file digests another publisher (publish.py) already sent.

        Entries older than PUBLISH_SHA_RETENTION_S are dropped on the way."""
        now = time.time()
        clean = [s for s in shas if isinstance(s, str) and re.fullmatch(r"[0-9a-f]{64}", s)]
        with self._db:
            self._db.execute(
                "DELETE FROM publish_shas WHERE seen_at < ?", (now - PUBLISH_SHA_RETENTION_S,)
            )
            for sha in clean:
                self._db.execute(
                    "INSERT INTO publish_shas (sha256, seen_at, source) VALUES (?, ?, ?) "
                    "ON CONFLICT (sha256) DO UPDATE SET seen_at = excluded.seen_at",
                    (sha, now, source),
                )
        return len(clean)

    def has_publish_sha(self, sha256: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM publish_shas WHERE sha256 = ? AND seen_at >= ?",
            (sha256, time.time() - PUBLISH_SHA_RETENTION_S),
        ).fetchone()
        return row is not None

    # -- queries shared with --status ---------------------------------------------

    def outbox_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self._db.execute(
            "SELECT COALESCE(reply_state, CASE WHEN command_id IS NULL THEN 'unpublished-event' "
            "ELSE 'awaiting' END) AS st, COUNT(*) AS n FROM outbox GROUP BY st"
        ):
            counts[row["st"]] = row["n"]
        return counts


# ---------------------------------------------------------------------------
# Capture pipeline
# ---------------------------------------------------------------------------


@dataclass
class Disposition:
    """What happened to one candidate from one source event.

    kind `enqueued`   = durably in the outbox, NOT yet published.
    kind `published`  = the transport accepted it.
    """

    kind: str  # published | enqueued | duplicate | held | skipped | unsupported | error
    detail: str = ""
    artifact_id: str | None = None
    revision: int | None = None


_AMBIGUOUS = object()  # sentinel: contained by an enrolled repo, identity foreign

HOLD_REASON_UNATTRIBUTED = (
    "working_directory absent, not under any indexed-ok registry repo_path, "
    "or attribution ambiguous (nested/worktree identity)"
)
HOLD_REASON_OUTSIDE_ROOT = "file_path outside the resolved project repo root"


@dataclass
class Attribution:
    """Outcome of Sidecar.attribute: exactly one of the three shapes.

    attributed -> project/repo_root/logical_path set
    held       -> hold_reason set
    denied     -> denied_fragment set (never persisted, never held)
    """

    project: dict[str, Any] | None = None
    repo_root: Path | None = None
    logical_path: str | None = None
    hold_reason: str | None = None
    denied_fragment: str | None = None


class Sidecar:
    def __init__(
        self,
        *,
        state: SidecarState,
        store_root: Path,
        registry: ProjectRegistry,
        service_name: str = "artifact-sidecar",
        publish_dedupe_s: float = 0.0,
        reply_wait_s: float = DEFAULT_REPLY_WAIT_S,
        machine: str | None = None,
    ):
        self.state = state
        self.store_root = store_root
        self.registry = registry
        self.service_name = service_name
        # A capture's first send waits this long so the agent's own
        # publish.py can run first (the runtime default is 300 s).
        self.publish_dedupe_s = float(publish_dedupe_s)
        self.reply_wait_s = float(reply_wait_s)
        self.machine = _sanitise_machine(machine) if machine else _machine_name()
        self._dir_cache: dict[str, Any] | None = None

    # -- project resolution --------------------------------------------------

    def resolve_project(self, candidate: Candidate) -> tuple[dict[str, Any], Path] | None:
        """Resolve the candidate's project through the registry.

        Returns (project_payload, project_repo_root) or None when attribution
        is ambiguous (the caller holds the capture). Attribution precedence:

          1. the event's working_directory resolved against registry
             repo_paths — deepest containment wins — never the sidecar cwd;
          2. the CANONICAL GIT IDENTITY of that directory: a linked worktree
             (e.g. /code/33GOD/bloodbank-artifact-sidecar) is physically
             inside the 33god umbrella but its git common-dir belongs to the
             enrolled bloodbank repo — attribution follows the git identity,
             never the umbrella. When the directory's repository belongs to
             NO enrolled project (a foreign nested repo), attribution is
             ambiguous and the capture is held, never guessed.
        """
        if candidate.project_slug is not None:
            # The source event names its own project (activity report): the
            # registry is the enrollment authority, no cwd is involved.
            entry = self.registry.entry_for_slug(candidate.project_slug)
            if entry is None:
                return None
            repo_path = entry.get("repo_path")
            return (
                {
                    "slug": candidate.project_slug,
                    "name": str(entry.get("name") or candidate.project_slug)[:120],
                },
                Path(str(repo_path)) if repo_path else Path("/"),
            )
        # PATH-FIRST attribution (Gap 3): an ABSOLUTE logical path names the
        # file's real home. A write whose absolute path lies under a registered
        # repo belongs to THAT repo's project even when the agent's cwd sat in
        # a sibling repo (BMAD docs for 33god written from cwd=pjangler).
        # Containment is not ambiguity: the registry picks the deepest repo
        # containing the file's directory and the same git-identity check runs
        # on that directory. No registered repo contains the file (or its
        # identity is foreign) -> fall back to the cwd rules below, whose
        # post-resolution containment check still holds an escaping path.
        lp = candidate.capture.logical_path
        if _is_absolute_logical(lp):
            file_dir = str(PurePosixPath(lp.replace("\\", "/")).parent)
            raw = self._resolve_dir(file_dir, raw=True)
            if raw is _AMBIGUOUS:
                # The file's directory sits in a repository no enrolled
                # project owns (foreign nested repo): never the umbrella,
                # and the cwd must not launder it either.
                return None
            if raw is not None:
                return raw
        wd = candidate.working_directory
        if not wd:
            return None
        return self._resolve_dir(wd)

    def _resolve_dir(self, wd: str, *, raw: bool = False) -> Any:
        """Registry + git-identity attribution of one directory (see
        resolve_project): (project, repo_root) or None; with raw=True the
        _AMBIGUOUS sentinel is returned as is (a registered repo contains the
        directory but its git identity belongs to no enrolled project).
        Memoised inside a hold re-evaluation pass only."""
        cache = self._dir_cache
        if cache is not None and wd in cache:
            result = cache[wd]
        else:
            result = self._resolve_dir_uncached(wd)
            if cache is not None:
                cache[wd] = result
        if result is _AMBIGUOUS and not raw:
            return None
        return result

    def _resolve_dir_uncached(self, wd: str) -> Any:
        ref = self.registry.resolve_by_repo_path(wd)
        if ref is None:
            return None
        entry = self.registry.entry_for_slug(ref.slug)
        if entry is None:
            return None
        repo_root = Path(str(entry.get("repo_path") or wd))

        # A directory deleted since the write (a removed worktree) still has
        # a verifiable identity: its nearest existing ancestor.
        identity = git_repo_identity(_nearest_existing_dir(wd))
        if identity is not None:
            toplevel, common_dir = identity
            picked_git = _git_dir_for(str(repo_root))
            if picked_git is not None and common_dir == picked_git:
                # Same repository (the wd may be a linked worktree of the
                # picked repo): the project stands, and the REPO ROOT for
                # path containment is the wd's own toplevel, because that is
                # where the event's file paths actually live.
                return {"slug": ref.slug, "name": ref.name}, Path(toplevel)
            # The wd's repository is not the containment pick's. If its git
            # identity belongs to ANOTHER enrolled repo, attribute there
            # (the worktree-inside-umbrella case); otherwise ambiguous -> hold.
            owner = self._repo_owner(toplevel, common_dir, exclude_slug=ref.slug)
            if owner is None:
                return _AMBIGUOUS
            owner_entry = self.registry.entry_for_slug(owner)
            if owner_entry is None:
                return None
            return (
                {"slug": owner, "name": str(owner_entry.get("name") or owner)},
                Path(toplevel),
            )
        return {"slug": ref.slug, "name": ref.name}, repo_root

    def _repo_owner(
        self, toplevel: str, common_dir: str, *, exclude_slug: str
    ) -> str | None:
        """The enrolled slug whose repository this git identity belongs to."""
        for entry in self.registry._projects.values():
            if not isinstance(entry, dict):
                continue
            slug = entry.get("slug")
            if not isinstance(slug, str) or slug == exclude_slug:
                continue
            rp = entry.get("repo_path")
            if not isinstance(rp, str) or not rp:
                continue
            try:
                rp_real = str(Path(rp).resolve(strict=False))
            except OSError:
                continue
            if toplevel == rp_real or common_dir == _git_dir_for(rp):
                return slug
        return None

    # -- the pipeline ----------------------------------------------------------

    def process(self, envelope: dict[str, Any]) -> list[Disposition]:
        """Process one agent event; returns dispositions for each candidate."""
        ce_type = envelope.get("type")
        dispositions: list[Disposition] = []
        candidates: list[Candidate] = []
        if ce_type == "bloodbank.agent.tool.completed":
            single = discovery.from_tool_completed(envelope)
            if single is not None:
                candidates.append(single)
            elif discovery.write_like_but_unsupported(envelope):
                dispositions.append(
                    Disposition(
                        kind="unsupported",
                        detail="write-family tool call without full inline content; no artifact inferred",
                    )
                )
            elif discovery.write_with_content_but_refused(envelope):
                dispositions.append(
                    Disposition(
                        kind="skipped",
                        detail=(
                            "write carried path+content but was refused: unsupported "
                            "extension, binary-from-inline, denied content location, "
                            "or no explicit user-facing signal (delivery marker / "
                            "producer output tree)"
                        ),
                    )
                )
        elif ce_type == "bloodbank.conversation.turn.completed":
            try:
                candidates.extend(discovery.from_turn_completed(envelope))
            except Exception as exc:  # noqa: BLE001 - adapter blowup contained
                dispositions.append(
                    Disposition(kind="error", detail=f"adapter failed: {type(exc).__name__}: {exc}")
                )
        elif ce_type == discovery.ACTIVITY_RECORDED_TYPE:
            try:
                candidates.extend(discovery.from_activity_recorded(envelope))
            except Exception as exc:  # noqa: BLE001 - adapter blowup contained
                dispositions.append(
                    Disposition(kind="error", detail=f"adapter failed: {type(exc).__name__}: {exc}")
                )

        for candidate in candidates:
            try:
                dispositions.append(self._process_candidate(envelope, candidate))
            except Exception as exc:  # noqa: BLE001 - one candidate must not kill its siblings
                dispositions.append(
                    Disposition(kind="error", detail=f"candidate processing failed: {type(exc).__name__}: {exc}")
                )
        return dispositions

    def _hold(
        self,
        envelope: dict[str, Any],
        candidate: Candidate,
        reason: str,
        sha: str,
        ref: str,
    ) -> Disposition:
        record = discovery.hold_record_from(
            envelope, candidate, reason=reason, sha256=sha, ref=ref
        )
        self.state.add_hold(record)
        return Disposition(kind="held", detail=reason)

    # -- attribution (shared by the live path, re-evaluation and resolution) --

    def precheck_denied(self, candidate: Candidate) -> str | None:
        """Step 0 path hygiene BEFORE persistence: the denylist applies to
        inline logical paths too (.env, config/, secrets/, scratch/ ...). The
        authoritative check is POST-resolution (see attribute); this one only
        short-circuits the store write for obviously denied inline locations
        (inline/ paths and relative paths judged as given). Returns the denied
        fragment or None."""
        lp = candidate.capture.logical_path
        pre_rel = (
            artifact_lib_logical_rel(lp, candidate.working_directory)
            if candidate.working_directory else lp
        )
        if lp.startswith(("inline/", "delivered/")) or not candidate.working_directory:
            return denied_path(pre_rel)
        return None

    def attribute(self, candidate: Candidate) -> "Attribution":
        """Registry attribution + project-relative logical path + denylist.

        The ONE rule set. A live capture, a hold re-evaluation and an
        operator resolution all land on the same (project, logical_path), so
        artifact_id never depends on which path produced the event.
        """
        resolved = self.resolve_project(candidate)
        if resolved is None:
            return Attribution(hold_reason=HOLD_REASON_UNATTRIBUTED)
        project, repo_root = resolved

        # Logical path: project-relative for file writes, inline/ and
        # delivered/ for extracted or explicitly delivered content. A
        # file_path escaping the repo root is held, not published
        # (path-traversal defence; bytes are inline so this is an
        # attribution check, not a read).
        logical_path = candidate.capture.logical_path
        if not logical_path.startswith(("inline/", "delivered/")):
            try:
                safe_resolve_under_root(Path(logical_path), repo_root, label="logical")
                logical_path = artifact_lib_logical_path(logical_path, str(repo_root))
            except (PathViolation, ValueError):
                return Attribution(hold_reason=HOLD_REASON_OUTSIDE_ROOT)
        # Authoritative denylist on the PROJECT-RELATIVE logical path, before
        # any state commit: repo-level .env/config/secrets/scratch content is
        # never persisted wherever the checkout lives.
        fragment = denied_path(logical_path)
        if fragment is not None:
            return Attribution(denied_fragment=fragment)
        return Attribution(project=project, repo_root=repo_root, logical_path=logical_path)

    def _process_candidate(
        self, envelope: dict[str, Any], candidate: Candidate
    ) -> Disposition:
        if len(candidate.capture.data) > MAX_CAPTURE_BYTES:
            return Disposition(kind="skipped", detail="capture exceeds size bound")
        if (
            candidate.project_slug is not None
            and self.registry.entry_for_slug(candidate.project_slug) is None
        ):
            # An activity report names its own project; a slug the pjangler
            # registry does not enroll is not guessed or held (a hold would
            # also drop the html twin). Observable, nothing persisted.
            return Disposition(
                kind="skipped",
                detail=(
                    f"project slug {candidate.project_slug!r} named by the source event "
                    "is not enrolled in the pjangler registry; not persisted"
                ),
            )
        render = candidate.capture.render
        if render is not None and (
            len(render.data) > MAX_CAPTURE_BYTES or render.data == candidate.capture.data
        ):
            render = None  # oversize, or not a distinct byte sequence: no twin

        fragment = self.precheck_denied(candidate)
        if fragment is not None:
            return Disposition(
                kind="skipped",
                detail=f"logical path matches denied fragment {fragment!r}; not persisted",
            )

        # 1. Bytes durable FIRST. The content is inline in the event; no
        #    local file read happens for capture.
        sha, _blob = put_blob(self.store_root, candidate.capture.data)
        ref = f"sha256:{sha}"
        if render is not None:
            put_blob(self.store_root, render.data)

        # 2./3. Attribution from the registry; never guess.
        attribution = self.attribute(candidate)
        if attribution.hold_reason is not None:
            return self._hold(envelope, candidate, attribution.hold_reason, sha, ref)
        if attribution.denied_fragment is not None:
            return Disposition(
                kind="skipped",
                detail=f"logical path matches denied fragment {attribution.denied_fragment!r}; not persisted",
            )
        return self._enqueue_attributed(
            envelope, candidate, attribution.project, attribution.logical_path, sha, ref
        )

    def _enqueue_attributed(
        self,
        envelope: dict[str, Any],
        candidate: Candidate,
        project: dict[str, Any],
        logical_path: str,
        sha: str,
        ref: str,
        *,
        guard_stale: bool = False,
    ) -> Disposition:
        """Ledger/revision checks, envelope build+validate, atomic enqueue.

        guard_stale: the source event is a REPLAY of an old capture (a hold
        re-evaluation or operator resolution), not a live one. When the head
        revision was captured from a NEWER source event, minting a revision
        from the old bytes would regress the artifact (the vault projector
        would overwrite the newer page): the replay is a duplicate.
        """
        artifact_id = artifact_id_for(project["slug"], logical_path)
        source_event_id = str(envelope.get("id"))

        # Processed-source ledger: an OLD source event replayed after a
        # newer revision exists is a no-op — the head sha comparison
        # alone would mint a bogus reverted revision.
        ledger = self.state._processed_row(artifact_id, source_event_id)
        if ledger is not None:
            return Disposition(
                kind="duplicate",
                detail=f"source event already processed at revision {ledger['revision']}",
                artifact_id=artifact_id,
                revision=int(ledger["revision"]),
            )

        prior = self.state.artifact_head(artifact_id)
        if prior is not None and prior["sha256"] == sha:
            return Disposition(
                kind="duplicate",
                detail=f"bytes unchanged at revision {prior['revision']}",
                artifact_id=artifact_id,
                revision=prior["revision"],
            )
        if guard_stale and prior is not None and _source_is_older(
            str(envelope.get("time")), str(prior["created_at"])
        ):
            return Disposition(
                kind="duplicate",
                detail=f"superseded: revision {prior['revision']} was captured from a newer source event",
                artifact_id=artifact_id,
                revision=prior["revision"],
            )
        revision = (prior["revision"] + 1) if prior is not None else 1

        # Build + validate the command BEFORE touching state or outbox.
        try:
            command = self._build_command(
                envelope, candidate, project, artifact_id, logical_path
            )
        except Exception as exc:  # noqa: BLE001
            return Disposition(kind="error", detail=f"envelope failed validation: {exc}")
        if _command_size(command) > PROJECT_ARTIFACT_CREATE_MAX_BYTES:
            if guard_stale:
                return Disposition(
                    kind="error",
                    detail=f"{COMMAND_TOO_LARGE_REASON}; not enqueued",
                )
            return self._hold(envelope, candidate, COMMAND_TOO_LARGE_REASON, sha, ref)
        try:
            validate_envelope(command)
        except (ContractViolation, Exception) as exc:  # noqa: BLE001
            return Disposition(kind="error", detail=f"envelope failed validation: {exc}")

        # Atomic state+outbox commit; the drain loop sends.
        artifact_row = {
            "artifact_id": artifact_id,
            "project_slug": project["slug"],
            "logical_path": logical_path,
            "revision": revision,
            "sha256": sha,
            "media_type": candidate.capture.media_type,
            "title": candidate.capture.title,
            "source_event_id": source_event_id,
            "published_event_id": None,
            "created_at": str(envelope.get("time")),
        }
        inserted = self.state.commit_artifact_and_outbox(
            artifact_row, source_event_id, command["id"], command,
            command_id=command["command_id"], first_due_in=self.publish_dedupe_s,
        )
        if not inserted:
            return Disposition(kind="duplicate", detail="command already enqueued",
                               artifact_id=artifact_id, revision=revision)
        return Disposition(
            kind="enqueued",
            detail="command durably enqueued",
            artifact_id=artifact_id,
            revision=revision,
        )

    def _build_command(
        self,
        source: dict[str, Any],
        candidate: Candidate,
        project: dict[str, Any],
        artifact_id: str,
        logical_path: str,
    ) -> dict[str, Any]:
        """The bloodbank.project.artifact.create command for one capture.

        Hand-built (the pattern of bin/bb-emit): command_id is a uuid4 minted
        now, once; it is the envelope id, the Nats-Msg-Id and identical on
        every resend. Private audience: no url_date, no share_token, no hubs.
        """
        capture = candidate.capture
        files, primary_path = _command_files(capture, candidate)
        kind = (
            "folder" if len(files) > 1
            else "page" if capture.media_type == "text/html"
            else "file"
        )
        logical = logical_path or primary_path
        title = _command_title(capture.title, primary_path)
        artifact: dict[str, Any] = {
            "name": _command_name(logical, artifact_id),
            "kind": kind,
            "audience": "private",
            "title": title,
            "entry": primary_path,
            "manifest_sha256": project_artifact_manifest_sha256(files),
            "files": files,
        }
        actor = source.get("actor") or {}
        origin: dict[str, Any] = {"tool": TOOL_NAME, "machine": self.machine}
        cli = actor.get("cli") if isinstance(actor, dict) else None
        if isinstance(cli, str) and cli.strip():
            origin["agent"] = {"cli": cli.strip()[:40]}
        origin["requested_at"] = _rfc3339_now()
        data = {
            "schema_version": 1,
            "project": {"slug": project["slug"], "name": str(project["name"])[:120]},
            "artifact": artifact,
            "options": {"index": False, "allow_link": []},
            "origin": origin,
        }
        command_id = str(uuid.uuid4())
        source_corr = source.get("correlationid")
        source_id = source.get("id")
        return {
            "specversion": "1.0",
            "id": command_id,
            "source": f"urn:33god:service:{self.service_name}",
            "type": COMMAND_TYPE,
            "subject": COMMAND_SUBJECT,
            "time": _rfc3339_now(),
            "datacontenttype": "application/json",
            "dataschema": f"apicurio://holyfields/{COMMAND_TYPE}/versions/1",
            "correlationid": source_corr if _is_uuid(source_corr) else command_id,
            "causationid": source_id if _is_uuid(source_id) else None,
            "producer": self.service_name,
            "service": self.service_name,
            "domain": "project",
            "kind": "command",
            "schemaref": f"{COMMAND_TYPE}.v1",
            "actor": {
                "type": "service",
                "agent_id": f"bloodbank.service.{self.service_name}",
                "cli": None,
                "provider": None,
                "model": None,
            },
            "ordering_key": f"project:{project['slug']}",
            "command_id": command_id,
            "idempotency_key": project_artifact_create_idempotency_key(data),
            "delivery": "single_consumer",
            "data": data,
        }

    # -- outbox drain -----------------------------------------------------------

    async def drain_outbox_async(
        self, send: Callable[[dict[str, Any], dict[str, str]], Awaitable[Any]]
    ) -> list[Disposition]:
        """Send every DUE outbox row through `send(envelope, headers)`.

        Command rows (the sidecar's only output):
          - before the FIRST accepted send the capture's primary sha256 is
            checked against the publish.py feed (publish_shas); a hit makes
            the row `deduped` and nothing is sent;
          - headers carry Nats-Msg-Id = command_id and, on every send after
            the first, Bb-Resend: <n>;
          - a PubAck is NOT a terminal state: the row stays awaiting, the next
            resend is due after max(reply_wait_s, backoff), and the service's
            reply (apply_reply) closes it. A transport error records the
            attempt on the existing backoff. Every send counts as an attempt.
        Plain event rows (no command_id, enqueued through state.enqueue) are
        the generic precedent: transport acceptance publishes them.
        """
        results: list[Disposition] = []
        for row in self.state.due():
            envelope = json.loads(row["envelope_json"])
            command_id = row.get("command_id")
            headers = {"Nats-Msg-Id": str(command_id or row["event_id"])}
            if command_id is None:
                try:
                    await send(envelope, headers)
                except Exception as exc:  # noqa: BLE001 - any transport error retries later
                    self.state.record_attempt(row["outbox_id"], f"{type(exc).__name__}: {exc}")
                    results.append(
                        Disposition(kind="error", detail=f"outbox publish failed: {exc}")
                    )
                    continue
                self.state._finish_publish(row)
                results.append(Disposition(
                    kind="published", detail="published", artifact_id=row["artifact_id"]))
                continue
            # Dedupe only before the FIRST attempt: once any send was tried
            # (even one whose PubAck was lost) the command may be on the stream.
            if row["published_at"] is None and int(row["attempts"] or 0) == 0:
                sha = _primary_sha(envelope)
                if sha is not None and self.state.has_publish_sha(sha):
                    self.state.mark_deduped(row["outbox_id"])
                    results.append(Disposition(
                        kind="deduped",
                        detail="publish.py already carries these bytes; no command sent",
                        artifact_id=row["artifact_id"], revision=row["revision"]))
                    continue
            # A resend is any send after one was tried or accepted; after an
            # operator `--retry-outbox` (attempts reset to 0) an accepted
            # command still goes out marked as a resend.
            if row["attempts"] > 0 or row["published_at"] is not None:
                headers["Bb-Resend"] = str(max(1, int(row["attempts"] or 0)))
            try:
                await send(envelope, headers)
            except Exception as exc:  # noqa: BLE001
                self.state.record_send(
                    row["outbox_id"], False, f"{type(exc).__name__}: {exc}"
                )
                results.append(
                    Disposition(kind="error", detail=f"command send failed: {exc}")
                )
                continue
            self.state.record_send(row["outbox_id"], True, None, self.reply_wait_s)
            results.append(Disposition(
                kind="sent", detail="command accepted by the transport; awaiting a reply",
                artifact_id=row["artifact_id"], revision=row["revision"]))
        return results

    # -- replies and the publish.py dedupe feed ---------------------------------

    def handle_reply(self, envelope: Any) -> bool:
        """Apply one artifact.create reply (core NATS) to its awaiting row.

        Applied only when kind == "reply", the type is the command's,
        causationid == data.command_id and that command_id is an awaiting row
        of this sidecar. Anything else (another client's reply, a wrong kind,
        a causation mismatch) is ignored with no state change."""
        if not isinstance(envelope, dict):
            return False
        data = envelope.get("data")
        if (
            envelope.get("kind") != "reply"
            or envelope.get("type") != COMMAND_TYPE
            or not isinstance(data, dict)
        ):
            return False
        command_id = data.get("command_id")
        if not isinstance(command_id, str) or envelope.get("causationid") != command_id:
            return False
        state = data.get("state")
        if not isinstance(state, str):
            return False
        ids = data.get("event_ids")
        fact_id = ids[0] if isinstance(ids, list) and ids and isinstance(ids[0], str) else None
        error = data.get("error")
        code = error.get("code") if isinstance(error, dict) and isinstance(error.get("code"), str) else None
        return self.state.apply_reply(command_id, state, fact_id, code)

    def record_published_command(self, envelope: Any) -> int:
        """Core feed (a): every NON-sidecar artifact.create command's file digests."""
        if not isinstance(envelope, dict) or envelope.get("kind") != "command" \
                or envelope.get("type") != COMMAND_TYPE:
            return 0
        data = envelope.get("data")
        origin = data.get("origin") if isinstance(data, dict) else None
        if not isinstance(origin, dict) or origin.get("tool") == TOOL_NAME:
            return 0
        artifact = data.get("artifact")
        return self._record_file_shas(artifact, "command")

    def record_published_fact(self, envelope: Any) -> int:
        """Durable feed (b): every NON-sidecar project.artifact.published fact."""
        if not isinstance(envelope, dict) or envelope.get("type") != PUBLISHED_FACT_TYPE:
            return 0
        data = envelope.get("data")
        origin = data.get("origin") if isinstance(data, dict) else None
        if not isinstance(origin, dict) or origin.get("tool") == TOOL_NAME:
            return 0
        return self._record_file_shas(data.get("artifact"), "fact")

    def _record_file_shas(self, artifact: Any, source: str) -> int:
        files = artifact.get("files") if isinstance(artifact, dict) else None
        if not isinstance(files, list):
            return 0
        shas = [f.get("sha256") for f in files if isinstance(f, dict)]
        return self.state.record_publish_shas(shas, source)

    # -- held-capture resolution ---------------------------------------------

    def _resolution_logical_path(
        self, record: dict[str, Any], slug: str, entry: dict[str, Any]
    ) -> str:
        """Project-relative logical path for an operator-resolved hold.

        The live path never stores an absolute path: a file write's logical
        path is relative to the repo toplevel, so artifact_id (a function of
        slug + logical path) matches what a live write of the same file would
        get. Roots tried in order: the file directory's own attribution when
        it resolves to THIS slug (worktree-aware toplevel), the slug's
        registry repo_path, then the hold's working directory (git toplevel
        when it still exists) for repos that were deleted or moved after the
        write. Under none of them: a held/<hold-id> synthetic path.
        """
        lp = str(record.get("logical_path") or "")
        if not lp:
            return f"held/{str(record['hold_id'])[:16]}"
        if not _is_absolute_logical(lp):
            return lp
        roots: list[Path] = []
        by_dir = self._resolve_dir(str(PurePosixPath(lp.replace("\\", "/")).parent))
        if by_dir is not None and by_dir[0]["slug"] == slug:
            roots.append(by_dir[1])
        if entry.get("repo_path"):
            roots.append(Path(str(entry["repo_path"])))
        wd = record.get("working_directory")
        if isinstance(wd, str) and wd:
            ident = git_repo_identity(wd)
            roots.append(Path(ident[0]) if ident is not None else Path(wd))
        for root in roots:
            try:
                safe_resolve_under_root(Path(lp), root, label="logical")
                return artifact_lib_logical_path(lp, str(root))
            except (PathViolation, ValueError):
                continue
        # The operator mapped a file that lies under none of those roots:
        # their decision stands, under the same synthetic location an
        # empty-path hold gets (never the absolute workstation path).
        return f"held/{str(record['hold_id'])[:16]}"

    @staticmethod
    def _source_from_hold(record: dict[str, Any]) -> dict[str, Any]:
        """A source-event stand-in carrying what the hold remembered, so the
        built event has the same producer/correlation/session fields the live
        path would have stamped. Holds written before provenance was recorded
        have no correlation: the source event id (a root-event convention)
        stands in rather than a random uuid."""
        source_event = record["source_event"]
        return {
            "id": str(source_event["id"]),
            "type": source_event["type"],
            "time": source_event["time"],
            "correlationid": record.get("correlation_id") or str(source_event["id"]),
            "producer": record.get("producer"),
            "actor": {"cli": record.get("cli")},
            "data": {
                "thread_id": record.get("thread_id"),
                "invocation_id": record.get("invocation_id"),
            },
        }

    def publish_resolution(self, hold_id: str) -> Disposition:
        """Publish a previously held capture after an operator resolved it."""
        record = self.state.hold(hold_id)
        if record is None:
            return Disposition(kind="error", detail=f"no hold with id {hold_id}")
        resolution = record.get("resolution")
        if isinstance(resolution, str):
            try:
                resolution = json.loads(resolution)
            except json.JSONDecodeError:
                resolution = None
        if not isinstance(resolution, dict) or not resolution:
            return Disposition(kind="error", detail="hold has no resolution; resolve it first")
        if resolution.get("dismissed"):
            return Disposition(
                kind="error",
                detail=f"hold was dismissed ({resolution['dismissed']}); not a deliverable",
            )
        slug = str(resolution.get("slug"))
        entry = self.registry.entry_for_slug(slug)
        if entry is None:
            return Disposition(kind="error", detail=f"slug {slug!r} not in registry")
        project = {"slug": slug, "name": str(entry.get("name") or slug)[:120]}
        try:
            data = get_blob(self.store_root, str(record["ref"]))
        except StoreError as exc:
            return Disposition(kind="error", detail=str(exc))
        logical_path = self._resolution_logical_path(record, slug, entry)
        fragment = denied_path(logical_path)
        if fragment is not None:
            return Disposition(
                kind="skipped",
                detail=f"logical path matches denied fragment {fragment!r}; not persisted",
            )
        candidate = Candidate(
            basis="operator_resolution",
            qualification_reason=f"operator resolved held capture ({record['reason']}) to {slug}",
            capture=Capture(
                title=str(record["title"]),
                logical_path=logical_path,
                media_type=str(record["media_type"]),
                data=data,
            ),
            working_directory=record.get("working_directory"),
        )
        return self._enqueue_attributed(
            self._source_from_hold(record), candidate, project, logical_path,
            str(record["sha256"]), str(record["ref"]), guard_stale=True,
        )

    # -- hold re-evaluation (Gap 5) --------------------------------------------

    @staticmethod
    def hold_basis(record: dict[str, Any]) -> str:
        """Detection basis of a hold: recorded on new holds, inferred from the
        source event type and logical path for the ones written before."""
        basis = record.get("basis")
        if isinstance(basis, str) and basis:
            return basis
        source_type = str((record.get("source_event") or {}).get("type") or "")
        lp = str(record.get("logical_path") or "")
        if source_type == "bloodbank.agent.tool.completed":
            return "agent_tool_write"
        if source_type == discovery.ACTIVITY_RECORDED_TYPE:
            return "project_activity_report"
        if lp.startswith("inline/mermaid/"):
            return "conversation_reply_mermaid"
        return "conversation_reply_delivered"

    REPLY_TEXT_DISMISS_REASON = (
        "reply text is conversation, not a deliverable "
        "(hermes blanket delivered=true retired 2026-12-04)"
    )

    def dismiss_reply_text_holds(self, *, apply: bool = False) -> dict[str, Any]:
        """Dismiss held REPLY-TEXT captures (inline/replies/...).

        They were qualified only by the retired Hermes policy that marked
        every completed reply delivered; under the current gate they would
        never be captured. Delivered-FILE holds (real bytes from MEDIA:
        attachments) are left alone. Dry-run by default; idempotent.
        """
        matched: list[str] = []
        for record in self.state.holds():
            if self.hold_basis(record) != "conversation_reply_delivered":
                continue
            if not str(record.get("logical_path") or "").startswith("inline/replies/"):
                continue
            matched.append(record["hold_id"])
        dismissed = 0
        if apply:
            for hold_id in matched:
                if self.state.dismiss_hold(hold_id, self.REPLY_TEXT_DISMISS_REASON):
                    dismissed += 1
        return {
            "mode": "apply" if apply else "dry-run",
            "matched": len(matched),
            "dismissed": dismissed,
            "reason": self.REPLY_TEXT_DISMISS_REASON,
        }

    WORKDIR_DISMISS_REASON = (
        "capture from a bmad-loop clone: story scratch, not a deliverable "
        "(the clone is not an enrolled project)"
    )

    def dismiss_workdir_holds(self, workdir: str, *, apply: bool = False) -> dict[str, Any]:
        """Dismiss every unresolved hold whose working directory is `workdir` or below it.

        A bmad-loop clone (isolation = none) writes spec and context files that no registry repo_path
        covers, so each one is held for good. The landing hook dismisses them per epic. Records and
        bytes stay (nothing is deleted). Dry-run by default; idempotent; a sibling path that merely
        shares the prefix (`<dir>-other`) is not matched.
        """
        root = str(workdir or "").rstrip("/")
        if not root or not root.startswith("/"):
            raise ValueError("workdir must be an absolute path")
        matched: list[str] = []
        for record in self.state.holds():
            wd = str(record.get("working_directory") or "").rstrip("/")
            if wd == root or wd.startswith(root + "/"):
                matched.append(record["hold_id"])
        dismissed = 0
        if apply:
            for hold_id in matched:
                if self.state.dismiss_hold(hold_id, self.WORKDIR_DISMISS_REASON):
                    dismissed += 1
        return {
            "mode": "apply" if apply else "dry-run",
            "workdir": root,
            "matched": len(matched),
            "dismissed": dismissed,
            "reason": self.WORKDIR_DISMISS_REASON,
        }

    def reevaluate_holds(
        self,
        *,
        apply: bool = False,
        limit: int | None = None,
        bases: set[str] | None = None,
    ) -> dict[str, Any]:
        """Replay unresolved holds through the CURRENT attribution rules.

        Holds are write-once: a hold made before a repo was indexed, or
        before a rule existed, would stay held forever. Each unresolved hold
        (oldest first, optionally filtered by detection basis) is rebuilt as
        the Candidate it was, run through the same `attribute` the live path
        uses, and, when it now attributes, enqueued (apply) with the hold
        marked resolved via `hold-reevaluate`. Dry-run (the default) writes
        nothing. Idempotent: an attributed hold whose artifact already exists
        is `duplicate` and is resolved without a second event; a re-run after
        apply finds nothing left to do.

        `limit` caps how many holds that now attribute are processed (a
        dry-run with the same limit shows exactly what apply would do).
        """
        self._dir_cache = {}
        try:
            return self._reevaluate(apply=apply, limit=limit, bases=bases)
        finally:
            self._dir_cache = None

    def _reevaluate(
        self, *, apply: bool, limit: int | None, bases: set[str] | None
    ) -> dict[str, Any]:
        by_basis: dict[str, dict[str, int]] = {}
        by_slug: dict[str, int] = {}
        items: list[dict[str, Any]] = []
        reply_cwd: dict[str, int] = {}
        reply_producer: dict[str, int] = {}
        reply_bucket: dict[str, dict[str, int]] = {}
        reasons: dict[str, int] = {}
        examined = 0
        attributing = 0
        stopped_at_limit = False
        not_examined = 0

        def bump(basis: str, outcome: str) -> None:
            row = by_basis.setdefault(basis, {})
            row[outcome] = row.get(outcome, 0) + 1

        holds = self.state.holds()
        for record in holds:
            basis = self.hold_basis(record)
            if bases is not None and basis not in bases:
                continue
            if stopped_at_limit:
                not_examined += 1
                continue
            examined += 1
            outcome, detail, slug, logical_path = self._reevaluate_one(record, basis, apply)
            bump(basis, outcome)
            if basis == "conversation_reply_delivered":
                cwd = str(record.get("working_directory") or "(none)")
                reply_cwd[cwd] = reply_cwd.get(cwd, 0) + 1
                producer = str(record.get("producer") or "(unrecorded)")
                reply_producer[producer] = reply_producer.get(producer, 0) + 1
                bucket = _cwd_bucket(record.get("working_directory"))
                row = reply_bucket.setdefault(bucket, {})
                row[outcome] = row.get(outcome, 0) + 1
            if outcome in ("still_held", "denied", "error"):
                reasons[detail] = reasons.get(detail, 0) + 1
                continue
            attributing += 1
            by_slug[slug] = by_slug.get(slug, 0) + 1
            items.append({
                "hold_id": record["hold_id"], "basis": basis, "outcome": outcome,
                "slug": slug, "logical_path": logical_path,
            })
            if limit is not None and attributing >= limit:
                stopped_at_limit = True

        def top(counts: dict[str, int], n: int = 25) -> list[dict[str, Any]]:
            ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
            return [{"key": k, "count": v} for k, v in ranked[:n]]

        totals: dict[str, int] = {}
        for row in by_basis.values():
            for outcome, n in row.items():
                totals[outcome] = totals.get(outcome, 0) + n
        return {
            "mode": "apply" if apply else "dry-run",
            "bases": sorted(bases) if bases else "all",
            "limit": limit,
            "unresolved_holds": len(holds),
            "examined": examined,
            "stopped_at_limit": stopped_at_limit,
            "not_examined": not_examined,
            "outcomes": totals,
            "by_basis": by_basis,
            "by_slug": by_slug,
            "reasons": reasons,
            # conversation_reply_delivered holds are NOT widened here (hermes
            # marks every reply delivered=true, so most are chatter from
            # home/workforce cwds); this is the breakdown the operator needs
            # to decide whether any of them deserves an attribution rule.
            "conversation_reply_delivered": {
                "by_cwd_bucket": reply_bucket,
                "by_cwd": top(reply_cwd),
                "by_producer": top(reply_producer),
            },
            "items": items[:500],
        }

    def _reevaluate_one(
        self, record: dict[str, Any], basis: str, apply: bool
    ) -> tuple[str, str, str, str]:
        """(outcome, detail, slug, logical_path) for one unresolved hold.

        outcome: attributed (dry-run) | enqueued | duplicate | still_held |
        denied | error. A still-held outcome leaves the hold untouched.
        """
        try:
            data = get_blob(self.store_root, str(record["ref"]))
        except (StoreError, KeyError) as exc:
            return "error", f"blob unreadable: {exc}", "", ""
        candidate = Candidate(
            basis=basis,
            qualification_reason=(
                str(record.get("qualification_reason") or "")
                or f"{basis} capture re-evaluated from a held record"
            ) + "; re-evaluated from hold",
            capture=Capture(
                title=str(record.get("title") or "untitled"),
                logical_path=str(record.get("logical_path") or ""),
                media_type=str(record.get("media_type") or "text/plain"),
                data=data,
            ),
            working_directory=record.get("working_directory"),
        )
        fragment = self.precheck_denied(candidate)
        if fragment is not None:
            return "denied", f"logical path matches denied fragment {fragment!r}", "", ""
        attribution = self.attribute(candidate)
        if attribution.hold_reason is not None:
            return "still_held", attribution.hold_reason, "", ""
        if attribution.denied_fragment is not None:
            return "denied", f"logical path matches denied fragment {attribution.denied_fragment!r}", "", ""
        project = attribution.project
        logical_path = attribution.logical_path
        slug = project["slug"]
        sha = str(record["sha256"])
        source = self._source_from_hold(record)
        if not apply:
            artifact_id = artifact_id_for(slug, logical_path)
            prior = self.state.artifact_head(artifact_id)
            ledger = self.state._processed_row(artifact_id, str(source["id"]))
            if ledger is not None or (prior is not None and prior["sha256"] == sha):
                return "duplicate", "artifact already published", slug, logical_path
            if prior is not None and _source_is_older(str(source["time"]), str(prior["created_at"])):
                return "duplicate", "superseded by a newer revision", slug, logical_path
            return "attributed", "would enqueue", slug, logical_path
        d = self._enqueue_attributed(
            source, candidate, project, logical_path, sha, str(record["ref"]), guard_stale=True
        )
        if d.kind == "error":
            return "error", d.detail, slug, logical_path
        # enqueued / duplicate: the artifact exists or is durably queued, so
        # the hold is closed. A crash between enqueue and this write re-runs
        # as `duplicate` and closes it then.
        self.state.resolve_hold(str(record["hold_id"]), slug, via="hold-reevaluate")
        return ("enqueued" if d.kind == "enqueued" else "duplicate"), d.detail, slug, logical_path


def _sanitise_machine(raw: str) -> str:
    raw = (raw or "").split(".")[0] or "unknown"
    raw = re.sub(r"[^A-Za-z0-9._-]", "-", raw).lstrip("-._") or "unknown"
    return raw[:63]


def _machine_name() -> str:
    return _sanitise_machine(socket.gethostname())


def _rfc3339_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_ABS_PATH_RE = re.compile(r"(?<![\w.])/(?:home|Users|root|tmp|var|etc|opt|srv|mnt)/")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _is_uuid(value: Any) -> bool:
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


def _command_size(command: dict[str, Any]) -> int:
    """Serialized size exactly as the contract measures it (AD-8)."""
    return len(json.dumps(command, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _primary_sha(command: dict[str, Any]) -> str | None:
    """sha256 of the command's primary (entry) file."""
    try:
        artifact = command["data"]["artifact"]
        for item in artifact["files"]:
            if item["path"] == artifact["entry"]:
                return str(item["sha256"])
    except (KeyError, TypeError):
        pass
    return None


_NAME_SUFFIX_LEN = 9  # "-" + artifact_id[:8]


def _command_name(logical_path: str, artifact_id: str) -> str:
    """Stable per (slug, logical_path): sanitised path (tail kept) + '-' + id[:8].

    Matches [a-z0-9][a-z0-9._-]* and at most 200 characters, so a new
    revision of the same file supersedes the same minio-private location."""
    text = re.sub(r"[^a-z0-9._-]+", "-", (logical_path or "").lower())
    text = text[-(200 - _NAME_SUFFIX_LEN):].lstrip("._-")
    return f"{text or 'capture'}-{artifact_id[:8]}"


def _safe_segment(title: str) -> str:
    """A capture title as one safe path segment ('' when nothing is left)."""
    text = _CONTROL_RE.sub("-", str(title or "")).replace("/", "-").replace("\\", "-").strip()
    # A leading dot would make the entry a hidden file the service skips.
    text = text.lstrip(".").strip()
    if text in ("", ".", ".."):
        return ""
    return text


def _command_files(
    capture: Any, candidate: Candidate
) -> tuple[list[dict[str, Any]], str]:
    """(files[], primary path). The primary file is the capture; a distinct
    render twin is a second file with its own extension."""
    ext = MEDIA_TYPE_EXTENSIONS.get(capture.media_type, "")
    primary = _safe_segment(capture.title) or f"capture{ext}"
    if len(primary) > 200:
        stem_ext = os.path.splitext(primary)[1]
        stem_ext = stem_ext if len(stem_ext) <= 16 else ""
        primary = primary[: 200 - len(stem_ext)] + stem_ext
    files = [_command_file(primary, capture.media_type, capture.data)]
    twin = capture.render
    if twin is not None and twin.data != capture.data and len(twin.data) <= MAX_CAPTURE_BYTES:
        stem = os.path.splitext(primary)[0] or primary
        twin_ext = MEDIA_TYPE_EXTENSIONS.get(twin.media_type, "")
        twin_path = f"{stem}{twin_ext}"
        if twin_path == primary or not twin_ext:
            twin_path = f"{stem}.render{twin_ext}"
        files.append(_command_file(twin_path, twin.media_type, twin.data))
    return files, primary


def _command_file(path: str, media_type: str, data: bytes) -> dict[str, Any]:
    try:
        inline = {"encoding": "utf8", "data": data.decode("utf-8")}
    except UnicodeDecodeError:
        inline = {"encoding": "base64", "data": base64.b64encode(data).decode("ascii")}
    return {
        "path": path,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "media_type": media_type,
        "inline": inline,
    }


def _command_title(title: str, primary_path: str) -> str:
    """Page/file title: bounded, no control characters, never a workstation path."""
    text = _CONTROL_RE.sub(" ", str(title or "")).strip()[:300].strip()
    if not text or _ABS_PATH_RE.search(text):
        return primary_path[:300]
    return text


def _source_is_older(source_time: str, head_time: str) -> bool:
    """True when source_time is strictly before head_time (both RFC3339).
    Unparseable times never claim staleness (the replay proceeds)."""
    from datetime import datetime, timezone

    def parse(text: str) -> datetime | None:
        try:
            value = datetime.fromisoformat(text.strip())
        except ValueError:
            return None
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    a, b = parse(source_time), parse(head_time)
    return a is not None and b is not None and a < b


def _nearest_existing_dir(path: str) -> str:
    """The path itself when it is a directory, else its nearest existing
    ancestor (bounded by the filesystem root)."""
    current = Path(path)
    while not current.is_dir() and current != current.parent:
        current = current.parent
    return str(current)


def _is_absolute_logical(path: str) -> bool:
    """True for an absolute filesystem logical path (not inline/ delivered/)."""
    text = (path or "").replace("\\", "/")
    return text.startswith("/") and not text.startswith(("inline/", "delivered/"))


def _cwd_bucket(cwd: Any) -> str:
    """Coarse bucket of a hold's working directory for the reply breakdown."""
    if not isinstance(cwd, str) or not cwd:
        return "no-cwd"
    home = str(Path.home())
    if cwd.rstrip("/") == home:
        return "home"
    if cwd.startswith(f"{home}/.agents/workforce"):
        return "workforce"
    if cwd.startswith(f"{home}/.hermes"):
        return "hermes-profile"
    if cwd.startswith("/tmp"):
        return "tmp"
    return "other"


def artifact_lib_logical_path(absolute_path: str, project_root: str) -> str:
    from artifact_lib import logical_path_for

    return logical_path_for(absolute_path, project_root)


def artifact_lib_logical_rel(path: str, working_directory: str) -> str:
    """Path relative to working_directory when derivable, else as given."""
    from pathlib import PurePosixPath

    try:
        return PurePosixPath(path.replace("\\", "/")).relative_to(
            PurePosixPath(working_directory.replace("\\", "/"))
        ).as_posix()
    except ValueError:
        return path


def _git_dir_for(repo_path: str) -> str | None:
    """Real path of a repo's .git dir ('.git' file indirection included), or None."""
    identity = git_repo_identity(repo_path)
    if identity is None:
        return None
    _top, common_dir = identity
    return common_dir


def _run_maybe_future(fut: Any, loop: Any) -> Any:
    """Await a future inside a running loop via a fresh task + wait."""
    import asyncio

    task = asyncio.ensure_future(fut, loop=loop)
    done = asyncio.wait({task})
    return task.result()


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
