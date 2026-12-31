"""SQLite durable uniqueness journal: stores only nonsecret intent metadata."""
from __future__ import annotations

import hmac
import sqlite3
import threading
import time

import wire


class StaleOwner(RuntimeError):
    """A later owner has activated, or this one never did."""


class Journal:
    """No deletion API: retained indefinitely, longer than the 14-day minimum."""
    def __init__(self, path, consumer: str, keys: dict[str, bytes], active_key: str):
        if not wire.token(consumer) or not wire.token(active_key) or active_key not in keys:
            raise ValueError("invalid journal configuration")
        if any(not wire.token(k) or type(v) is not bytes or len(v) != 32 for k, v in keys.items()):
            raise ValueError("invalid journal keys")
        self.consumer, self.keys, self.active_key = consumer, dict(keys), active_key
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS executions (consumer TEXT NOT NULL, command_id TEXT NOT NULL, idem TEXT NOT NULL, caller TEXT NOT NULL, key_version TEXT NOT NULL, fingerprint BLOB NOT NULL, first_claim INTEGER NOT NULL, outcome TEXT, PRIMARY KEY (consumer, command_id), UNIQUE (consumer, idem))")
        self.db.execute("CREATE TABLE IF NOT EXISTS owners (consumer TEXT NOT NULL, epoch INTEGER NOT NULL, instance TEXT NOT NULL, PRIMARY KEY (consumer, epoch), UNIQUE (consumer, instance))")
        self.epoch = None

    def activate(self, instance: str) -> None:
        """Record a new owner. From here every earlier owner's writes are refused."""
        if not wire.token(instance):
            raise ValueError("invalid instance")
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                last = self._last_epoch()
                try:
                    self.db.execute("INSERT INTO owners VALUES (?,?,?)", (self.consumer, last + 1, instance))
                except sqlite3.IntegrityError:
                    raise ValueError("instance already used") from None
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.epoch = last + 1

    def _last_epoch(self) -> int:
        return self.db.execute("SELECT coalesce(max(epoch), 0) FROM owners WHERE consumer=?", (self.consumer,)).fetchone()[0]

    def _require_current(self) -> None:
        """Inside a write transaction, so no owner can activate before it commits."""
        if self.epoch is None or self._last_epoch() != self.epoch:
            raise StaleOwner("not the current owner")

    def _transaction(self, step):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self._require_current()
                result = step()
                self.db.execute("COMMIT")
                return result
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def _find(self, command_id, idem, caller, envelope):
        """None if neither key is known, else the stored outcome or a conflict."""
        rows = self.db.execute("SELECT command_id, idem, caller, key_version, fingerprint, outcome FROM executions WHERE consumer=? AND (command_id=? OR idem=?)", (self.consumer, command_id, idem)).fetchall()
        if not rows:
            return None
        if len(rows) != 1:
            return "command_conflict"
        cid, old_idem, principal, version, fingerprint, outcome = rows[0]
        if version not in self.keys:
            raise RuntimeError("journal key unavailable")
        candidate = wire.journal_fingerprint(envelope, self.keys[version])
        if cid != command_id or old_idem != idem or principal != caller or not hmac.compare_digest(fingerprint, candidate):
            return "command_conflict"
        if outcome is None:
            self.db.execute("UPDATE executions SET outcome='execution_uncertain' WHERE consumer=? AND command_id=? AND outcome IS NULL", (self.consumer, command_id))
            return "execution_uncertain"
        return outcome

    def recorded(self, command_id: str, idem: str, caller: str, envelope: dict) -> str | None:
        """The outcome of this exact command if it was ever claimed.

        A conflict is not reported here: ``claim`` does that, once authorized.
        """
        found = self._transaction(lambda: self._find(command_id, idem, caller, envelope))
        return None if found == "command_conflict" else found

    def claim(self, command_id: str, idem: str, caller: str, envelope: dict, *, may_claim=lambda: True) -> str:
        def step():
            found = self._find(command_id, idem, caller, envelope)
            if found is not None:
                return found
            if not may_claim():
                return "secret_unavailable"
            fingerprint = wire.journal_fingerprint(envelope, self.keys[self.active_key])
            self.db.execute("INSERT INTO executions VALUES (?,?,?,?,?,?,?,NULL)", (self.consumer, command_id, idem, caller, self.active_key, fingerprint, int(time.time())))
            return "claimed"
        return self._transaction(step)

    def finish(self, command_id: str, outcome: str) -> None:
        if outcome not in ("success", "secret_unavailable", "execution_uncertain"):
            raise ValueError("invalid outcome")

        def step():
            cur = self.db.execute("UPDATE executions SET outcome=? WHERE consumer=? AND command_id=? AND outcome IS NULL", (outcome, self.consumer, command_id))
            if cur.rowcount != 1:
                raise RuntimeError("invalid journal state")
        self._transaction(step)

    def close(self) -> None:
        with self.lock:
            self.db.close()
