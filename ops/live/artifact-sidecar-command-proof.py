#!/usr/bin/env python3
"""Live proof for story 5.2: the artifact-sidecar sends commands (real bus, real artifact-service).

It only OBSERVES. The agent first writes a probe file with its own Write tool into an enrolled
project's producer-output tree (for example `~/code/33GOD/bloodbank/_bmad-output/...`), so the real
hook -> bus -> sidecar chain captures it; this script then follows that one capture to the end:

  ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-sidecar-command-proof.py \\
      --probe <path> [--dedupe-probe <path>] [--timeout 720] [--evidence-dir <dir>]

Steps:

  A  capture   -> the sidecar's own state has an `artifacts` row for the probe (sha256 equals the file),
                  whose source event is the agent's tool.completed event
  B  command   -> the outbox row for that (artifact_id, revision) holds a `bloodbank.project.artifact.create`
                  COMMAND: origin.tool artifact-sidecar, audience private, causationid == the source event id,
                  command_id == envelope id, the entry file's sha256 == the probe's, no absolute path anywhere
  C  reply     -> the row ends terminal (published|duplicate|superseded) and the service ledger holds the same
                  command_id, final, in the same state
  D  fact      -> the service's own outbox holds the fact for that command: type project.artifact.published,
                  host minio-private, no entry_url, origin.tool artifact-sidecar, causationid == command_id;
                  Candystore has the fact id
  V  vault     -> the vault projector projected that fact (projections row) and the vault path exists
  P  parity    -> `artifact-parity.py --legs sidecar,vault` lists no miss naming this command or fact
  X  dedupe    -> (with --dedupe-probe) `publish.py` publishes the second probe file, and that capture's
                  row ends `deduped` with NO command ever sent (the agent's own publish won)

Evidence (ids, states, digests and counts only: never a body, a path, a URL or a secret) is written to
`ops/live/evidence/artifact-sidecar-5-2/proof-<stamp>.json`. Exit 1 when any check fails.
Needs docker (the Candystore psql) and the real sidecar, service and projector running the story 5.2 code.
Note: --dedupe-probe really publishes that file to the projects bucket (there is no delete until story 5.3).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
HOME = Path.home()
SIDECAR_DB = HOME / ".local/state/artifact-sidecar/state.sqlite3"
SERVICE_DB = HOME / ".local/state/artifact-service/state.sqlite3"
VAULT_DB = HOME / ".local/state/artifact-vault-projector/state.sqlite3"
PUBLISH_PY = HOME / ".agents/skills/artifacts/scripts/publish.py"
PARITY = REPO / "ops" / "live" / "artifact-parity.py"
EVIDENCE_DIR = REPO / "ops" / "live" / "evidence" / "artifact-sidecar-5-2"
TERMINAL = ("published", "duplicate", "superseded")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ABS_PATH = re.compile(r"(^|[\s\"'=])(/home/|/Users/|/tmp/|/var/|/root/)")


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def one(path: Path, sql: str, params: tuple = ()) -> dict | None:
    conn = ro(path)
    try:
        r = conn.execute(sql, params).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def psql(sql: str) -> str:
    out = subprocess.run(
        ["docker", "exec", "-i", "candystore-postgres", "psql", "-U", "candystore", "-d", "candystore",
         "-At", "-F", "|", "-f", "-"],
        input=sql, capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError(f"candystore query exited {out.returncode}")
    return out.stdout.strip()


class Proof:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.checks: list[dict] = []
        self.evidence: dict = {"started": datetime.now(timezone.utc).isoformat(), "steps": {}}

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
        return bool(ok)

    @staticmethod
    def wait_for(fn, timeout: float, every: float = 3.0):
        deadline = time.monotonic() + timeout
        while True:
            value = fn()
            if value:
                return value
            if time.monotonic() >= deadline:
                return None
            time.sleep(every)

    # -------------------------------------------------------------------- lookups

    def capture_row(self, probe: Path, sha: str) -> dict | None:
        """The sidecar `artifacts` row for this file: logical_path is the project-relative path of the
        write, so the absolute probe path must end with it; the sha pins it to these bytes."""
        conn = ro(self.args.sidecar_db)
        try:
            rows = conn.execute(
                "select artifact_id, revision, logical_path, sha256, source_event_id, project_slug "
                "from artifacts where sha256 = ? order by created_at desc", (sha,)).fetchall()
        finally:
            conn.close()
        tail = probe.resolve().as_posix()
        for r in rows:
            logical = str(r["logical_path"]).replace("\\", "/")
            if tail == logical or tail.endswith("/" + logical.lstrip("/")):
                return dict(r)
        return None

    def outbox_row(self, artifact_id: str, revision: int) -> dict | None:
        return one(self.args.sidecar_db,
                   "select command_id, envelope_json, reply_state, fact_id, attempts, published_at, last_error "
                   "from outbox where artifact_id = ? and revision = ?", (artifact_id, revision))

    def projection(self, fact_id: str) -> dict | None:
        return one(self.args.vault_db,
                   "select event_id, vault_path from projections where lower(event_id) = ?", (fact_id,))

    # -------------------------------------------------------------------- the main flow

    def follow(self, label: str, probe: Path, *, expect_deduped: bool = False) -> dict:
        print(f"{label}: follow the capture of the probe file")
        sha = sha256_of(probe)
        step: dict = {"sha256": sha}
        self.evidence["steps"][label] = step
        cap = self.wait_for(lambda: self.capture_row(probe, sha), self.args.capture_timeout)
        if not self.check(f"{label}A: the sidecar captured the probe (artifacts row, same sha256)", cap is not None):
            return step
        step.update(artifact_id=cap["artifact_id"], revision=cap["revision"],
                    source_event_id=cap["source_event_id"], project=cap["project_slug"])
        row = self.wait_for(lambda: self.outbox_row(cap["artifact_id"], cap["revision"]), 30)
        if not self.check(f"{label}A: an outbox row exists for (artifact_id, revision)", row is not None):
            return step
        command = json.loads(row["envelope_json"])
        command_id = row["command_id"]
        step["command_id"] = command_id
        data = command.get("data") or {}
        artifact = data.get("artifact") or {}
        entry = artifact.get("entry")
        entry_file = next((f for f in artifact.get("files") or [] if f.get("path") == entry), {})
        self.check(f"{label}B: type bloodbank.project.artifact.create, kind command, cmd subject",
                   command.get("type") == "bloodbank.project.artifact.create" and command.get("kind") == "command"
                   and command.get("subject") == "bloodbank.cmd.project.artifact.create")
        self.check(f"{label}B: origin.tool artifact-sidecar, audience private",
                   (data.get("origin") or {}).get("tool") == "artifact-sidecar"
                   and artifact.get("audience") == "private")
        self.check(f"{label}B: causationid is the source agent event id",
                   command.get("causationid") == cap["source_event_id"])
        self.check(f"{label}B: command_id == envelope id (the Nats-Msg-Id)",
                   command.get("command_id") == command.get("id") == command_id)
        self.check(f"{label}B: the entry file's sha256 is the probe's", entry_file.get("sha256") == sha)
        self.check(f"{label}B: no absolute path in the command data", not ABS_PATH.search(json.dumps(data)))
        if expect_deduped:
            return self.follow_deduped(label, row, cap, step)
        if artifact.get("name"):  # DW-38: a private artifact of the sidecar's own command; removed on the way out
            LEDGER.private(str(artifact["name"]), project=str((data.get("project") or {}).get("slug") or cap["project_slug"]))

        def terminal():
            r = self.outbox_row(cap["artifact_id"], cap["revision"])
            return r if r and r["reply_state"] in TERMINAL else None

        done = self.wait_for(terminal, self.args.timeout)
        now = done or self.outbox_row(cap["artifact_id"], cap["revision"]) or row
        if not self.check(f"{label}C: the outbox row ends terminal (published|duplicate|superseded)", bool(done),
                          now["reply_state"] or f"awaiting, attempts={now['attempts']}"):
            return step
        step["reply_state"] = done["reply_state"]
        step["fact_id"] = done["fact_id"]
        ledger = one(self.args.service_db, "select state, final from ledger where command_id = ?", (command_id,))
        self.check(f"{label}C: the service ledger has the command, final, same state",
                   ledger is not None and ledger["final"] == 1 and ledger["state"] == done["reply_state"],
                   ledger["state"] if ledger else "no ledger row")
        fact_row = one(self.args.service_db,
                       "select event_id, envelope_json from outbox where command_id = ?", (command_id,))
        if fact_row is None:
            self.check(f"{label}D: a {done['reply_state']} command names the earlier fact", bool(done["fact_id"]))
            return step
        fact = json.loads(fact_row["envelope_json"])
        fdata = fact.get("data") or {}
        fart = fdata.get("artifact") or {}
        self.check(f"{label}D: the fact is project.artifact.published on host minio-private",
                   fact.get("type") == "bloodbank.project.artifact.published" and fart.get("host") == "minio-private")
        self.check(f"{label}D: the fact carries no entry_url, url_date or share_token_sha256",
                   not any(k in fart for k in ("entry_url", "url_date", "share_token_sha256")))
        self.check(f"{label}D: origin.tool artifact-sidecar, causationid == command_id",
                   (fdata.get("origin") or {}).get("tool") == "artifact-sidecar"
                   and fact.get("causationid") == command_id)
        fid = str(fact_row["event_id"]).lower()
        step["fact_id"] = fid
        self.check(f"{label}D: the reply named this fact", not done["fact_id"] or str(done["fact_id"]).lower() == fid)
        in_candystore = UUID_RE.match(fid) is not None and psql(
            f"select count(*) from events where id::text = '{fid}'") == "1"
        self.check(f"{label}D: Candystore archived the fact", in_candystore)
        if not self.args.no_vault:
            proj = self.wait_for(lambda: self.projection(fid), self.args.vault_timeout)
            self.check(f"{label}V: the vault projector projected the fact", proj is not None)
            if proj:
                self.check(f"{label}V: the vault path exists", Path(proj["vault_path"]).exists())
                step["projected"] = True
        return step

    def follow_deduped(self, label: str, row: dict, cap: dict, step: dict) -> dict:
        def deduped():
            r = self.outbox_row(cap["artifact_id"], cap["revision"])
            return r if r and r["reply_state"] == "deduped" else None

        done = self.wait_for(deduped, self.args.timeout)
        state = (self.outbox_row(cap["artifact_id"], cap["revision"]) or {}).get("reply_state")
        self.check(f"{label}X: the row ends `deduped`", bool(done), str(state))
        if done:
            self.check(f"{label}X: no command was ever sent (published_at empty)", done["published_at"] is None)
            n = one(self.args.service_db, "select count(*) as n from ledger where command_id = ?",
                    (row["command_id"],))
            self.check(f"{label}X: the service ledger never saw the sidecar's command", n is not None and n["n"] == 0)
        step["reply_state"] = state
        return step

    def publish_dedupe_probe(self, probe: Path) -> None:
        """Run publish.py on the second probe FIRST: it must land inside the sidecar's dedupe window
        (300 s from the capture), and following the main probe to its terminal state takes longer."""
        print("X: publish the second probe with publish.py (the agent's own publish)")
        started = time.time()
        proc = subprocess.run([sys.executable, str(PUBLISH_PY), str(probe)], capture_output=True, text=True,
                              timeout=180, cwd=str(probe.parent))
        self.check("X: publish.py published the second probe", proc.returncode == 0, f"exit {proc.returncode}")
        hit = re.search(r"/projects/([^/\s]+)/(\d{4}-\d{2}-\d{2})/([^/\s]+)/", proc.stdout or "")
        if hit:  # DW-38: its page is a probe too (the URL names project, day and name)
            LEDGER.page(hit.group(3), project=hit.group(1), date=hit.group(2))
        self.evidence["dedupe_publish_seconds"] = round(time.time() - started, 1)

    def parity(self) -> None:
        print("P: parity legs sidecar and vault")
        out = subprocess.run(
            [sys.executable, str(PARITY), "--legs", "sidecar,vault", "--json", "--soft-exit", "--no-state",
             "--no-metrics", "--sidecar-db", str(self.args.sidecar_db), "--vault-db", str(self.args.vault_db),
             "--service-db", str(self.args.service_db)],
            capture_output=True, text=True, timeout=300)
        try:
            legs = json.loads(out.stdout)["legs"]
        except (ValueError, KeyError):
            self.check("P: parity ran and printed JSON", False, f"exit {out.returncode}")
            return
        mine = {v for s in self.evidence["steps"].values() for k, v in s.items() if k in ("command_id", "fact_id") and v}
        for name in ("sidecar", "vault"):
            leg = legs.get(name) or {}
            ids = [m.get("id", "") for m in leg.get("misses", [])]
            self.check(f"P: the {name} leg evaluated (not an error)", bool(leg) and leg.get("status") != "error",
                       str(leg.get("status")))
            self.check(f"P: the {name} leg lists no miss for this proof's command or fact",
                       not any(i.split(":", 1)[-1].split("@")[0] in mine for i in ids))
            self.evidence.setdefault("parity", {})[name] = {"status": leg.get("status"), "missing": leg.get("missing")}

    def run(self) -> int:
        probe = Path(self.args.probe).expanduser()
        print(f"artifact-sidecar command proof (story 5.2) probe={probe.name}")
        if not self.check("the probe file exists", probe.is_file()):
            return 1
        for unit in ("bloodbank-artifact-sidecar", "bloodbank-artifact-service", "bloodbank-artifact-vault-projector"):
            active = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)
            if not self.check(f"unit {unit} is active", active.stdout.strip() == "active"):
                return 1
        dedupe = Path(self.args.dedupe_probe).expanduser() if self.args.dedupe_probe else None
        if dedupe is not None:
            if not self.check("the dedupe probe file exists", dedupe.is_file()):
                return 1
            self.publish_dedupe_probe(dedupe)
        self.follow("main", probe)
        if dedupe is not None:
            self.follow("X", dedupe, expect_deduped=True)
        self.parity()
        self.evidence["cleanup"] = LEDGER.sweep()
        self.check("cleanup: every probe is deleted through the service and retired from the vault", LEDGER.all_clean())
        failed = [c for c in self.checks if not c["ok"]]
        self.evidence.update(finished=datetime.now(timezone.utc).isoformat(), checks=self.checks,
                             passed=len(self.checks) - len(failed), failed=len(failed))
        out_dir = Path(self.args.evidence_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"proof-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
        path.write_text(json.dumps(self.evidence, indent=2) + "\n")
        print(f"evidence: {path.relative_to(REPO) if path.is_relative_to(REPO) else path.name}")
        print(f"{len(self.checks) - len(failed)} passed, {len(failed)} failed")
        return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--probe", required=True, help="the file the agent wrote (inside an enrolled project)")
    ap.add_argument("--dedupe-probe", help="a second written file: publish.py runs on it and its row must end deduped")
    ap.add_argument("--timeout", type=float, default=720.0,
                    help="seconds to wait for a terminal state (the dedupe window alone is 300 s)")
    ap.add_argument("--capture-timeout", type=float, default=120.0)
    ap.add_argument("--vault-timeout", type=float, default=120.0)
    ap.add_argument("--no-vault", action="store_true")
    ap.add_argument("--sidecar-db", type=Path, default=SIDECAR_DB)
    ap.add_argument("--service-db", type=Path, default=SERVICE_DB)
    ap.add_argument("--vault-db", type=Path, default=VAULT_DB)
    ap.add_argument("--evidence-dir", type=Path, default=EVIDENCE_DIR)
    return Proof(ap.parse_args()).run()


if __name__ == "__main__":
    sys.exit(main())
