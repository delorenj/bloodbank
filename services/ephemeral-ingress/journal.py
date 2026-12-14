"""SQLite durable uniqueness journal: stores only nonsecret intent metadata."""
from __future__ import annotations

import hmac
import sqlite3
import threading
import time

import wire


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

    def claim(self, command_id: str, idem: str, caller: str, envelope: dict, *, may_claim=lambda: True) -> str:
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                rows = self.db.execute("SELECT command_id, idem, caller, key_version, fingerprint, outcome FROM executions WHERE consumer=? AND (command_id=? OR idem=?)", (self.consumer, command_id, idem)).fetchall()
                if rows:
                    if len(rows) != 1:
                        result = "command_conflict"
                    else:
                        cid, old_idem, principal, version, fingerprint, outcome = rows[0]
                        if version not in self.keys:
                            raise RuntimeError("journal key unavailable")
                        candidate = wire.journal_fingerprint(envelope, self.keys[version])
                        if cid != command_id or old_idem != idem or principal != caller or not hmac.compare_digest(fingerprint, candidate):
                            result = "command_conflict"
                        else:
                            if outcome is None:
                                self.db.execute("UPDATE executions SET outcome='execution_uncertain' WHERE consumer=? AND command_id=? AND outcome IS NULL", (self.consumer, command_id))
                                result = "execution_uncertain"
                            else:
                                result = outcome
                elif not may_claim():
                    result = "secret_unavailable"
                else:
                    fingerprint = wire.journal_fingerprint(envelope, self.keys[self.active_key])
                    self.db.execute("INSERT INTO executions VALUES (?,?,?,?,?,?,?,NULL)", (self.consumer, command_id, idem, caller, self.active_key, fingerprint, int(time.time())))
                    result = "claimed"
                self.db.execute("COMMIT")
                return result
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def finish(self, command_id: str, outcome: str) -> None:
        if outcome not in ("success", "secret_unavailable", "execution_uncertain"):
            raise ValueError("invalid outcome")
        with self.lock:
            cur = self.db.execute("UPDATE executions SET outcome=? WHERE consumer=? AND command_id=? AND outcome IS NULL", (outcome, self.consumer, command_id))
            if cur.rowcount != 1:
                raise RuntimeError("invalid journal state")

    def close(self) -> None:
        with self.lock:
            self.db.close()
