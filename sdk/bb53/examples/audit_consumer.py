"""Offline audit-consumption example; never connects to a broker or reads journals.

Callers provide a disposable SQLite path. Production audit and publisher state
are owned elsewhere; this illustrates distinct membership, not envelope totals.
"""
from __future__ import annotations

import importlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services/agent-hooks"))
from core.validate import validate_envelope
from core.service_observation import source_partition

MODELS = importlib.import_module("sdk.bb53.models")
INVENTORY = json.loads((ROOT / "sdk/bb53/inventory.json").read_text())
DECLARED = set(json.loads((ROOT / "sdk/bb53/type-constants.json").read_text()))
EXPORTS = {row["type"]: row["python_export"] for row in INVENTORY}


class AuditFixture:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS batches (id TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS observations (
                id TEXT PRIMARY KEY, family TEXT NOT NULL, batch TEXT NOT NULL,
                partition TEXT NOT NULL, incident TEXT, evidence TEXT);
        """)

    def close(self):
        self.db.close()

    def accept(self, envelope: dict) -> bool:
        if envelope["type"] not in DECLARED:
            raise ValueError("undeclared: do not alias legacy spellings")
        # The generated SDK checks its payload types. Canonical validation also
        # enforces JSON Schema conditionals and cross-field/count/privacy rules.
        model = getattr(MODELS, EXPORTS[envelope["type"]])
        model.model_validate(envelope)
        validate_envelope(envelope)
        if not envelope["type"].startswith("bloodbank.system.service."):
            raise ValueError("this example counts monitoring observations only")
        body = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
        with self.db:
            existing = self.db.execute("SELECT body FROM batches WHERE id=?", (envelope["id"],)).fetchone()
            if existing:
                if existing[0] != body:
                    raise ValueError("retry changed saved batch bytes")
                return False
            rows = envelope["data"]["observations"]
            for row in rows:
                if self.db.execute("SELECT 1 FROM observations WHERE id=?", (row["observation_id"],)).fetchone():
                    raise ValueError("overlapping batch membership (initial must be excluded from summary)")
            self.db.execute("INSERT INTO batches VALUES (?,?)", (envelope["id"], body))
            partition = json.dumps(source_partition(envelope["data"]["source"]), separators=(",", ":"))
            self.db.executemany("INSERT INTO observations VALUES (?,?,?,?,?,?)", [
                (row["observation_id"], envelope["type"], envelope["id"], partition, row["incident_id"], row["incident_evidence"])
                for row in rows
            ])
        return True

    def totals(self):
        return dict(self.db.execute("SELECT family, count(*) FROM observations GROUP BY family"))

    def evidenced_incidents(self):
        # Local evidence labels only associate within the same host/boot/manager/UID.
        # Return the partition too: equal local incident labels are not global IDs.
        return [{"source_partition": json.loads(partition), "incident_id": incident}
                for partition, incident in self.db.execute("""
            SELECT partition, incident FROM observations WHERE incident IS NOT NULL
            GROUP BY partition, incident
            HAVING count(DISTINCT evidence)=1
                AND max(family='bloodbank.system.service.failed')=1
                AND max(family='bloodbank.system.service.oom_killed')=1
            ORDER BY partition, incident
        """)]
