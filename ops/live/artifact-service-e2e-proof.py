#!/usr/bin/env python3
"""End-to-end live proof for artifact-service as a systemd unit (story 1.7). Reusable gate for every
later I-16 story that changes the command path (2.5 default-on, 3.x video).

Run it with the unit running (real MinIO, NATS, Candystore). The unit holds the storage credentials,
so this script needs none; it drives the real client scripts and only observes:

  ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-e2e-proof.py \\
      [--unit bloodbank-artifact-service] [--tag e2e-<stamp>] [--skip-crash] [--timeout 90]

Steps (each publish runs `publish.py` with an isolated client spool; a core
NATS subscription to the reply subject `bloodbank.rpy.project.artifact.create` and to the fact subject
`bloodbank.evt.project.artifact.published` is open for the whole run and counts the messages whose
`causationid` equals the step's command_id):

  A  a page          -> published; exactly 1 reply, 1 fact for the command_id; Candystore row with producer
                        and service `artifact-service`, basis `artifact_service`, causationid = command_id;
                        anonymous GET sha256 equals the local file
  F  a folder        -> same, for html, css and a binary; every file's anonymous sha256
  D  rerun A and F   -> `duplicate`, 1 reply, no fact for the new command_ids, Candystore holds one
                        fact per idempotency key
  K  crash           -> `systemctl --user stop`; publish -> `pending` (ok, exit 0) with a spool entry and a
                        deterministic URL; `start` -> reply and fact for that command_id; wait past the
                        120 s stream dedupe window; `bus.py --replay` -> spool resolved, the ledger holds
                        1 row, Candystore 1 fact, sha256 equal (the replay resends the same command_id,
                        so the reply subject sees the original reply plus the stored one: 2 replies,
                        still 1 ledger row and 1 fact)
  P  parity          -> `artifact-parity.py --legs command` reads missing 0

It prints ids, states, sha256 digests and counts only: never a token, a body or a presigned URL;
hub-token index URLs are masked `index-<hub-token>.html`. Exit 1 when any check fails.
Needs nats-py (the mise python has it), docker (Candystore psql) and systemctl --user.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

import nats

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
SKILL_SCRIPTS = Path.home() / "code" / "skillex" / "all-skills" / "artifacts" / "scripts"
PARITY = REPO / "ops" / "live" / "artifact-parity.py"
REPLY_SUBJECT = "bloodbank.rpy.project.artifact.create"
FACT_SUBJECT = "bloodbank.evt.project.artifact.published"
DEDUPE_WINDOW_S = 120
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
HUB_RE = re.compile(r"index-[0-9a-f]{12,64}\.html")
SERVICE_DB = Path.home() / ".local/state/artifact-service/state.sqlite3"
TERMINAL = {"published", "duplicate", "superseded", "rejected", "failed"}


def mask(text: str) -> str:
    return HUB_RE.sub("index-<hub-token>.html", text)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def anonymous_get(url: str) -> tuple[int, bytes]:
    """A plain GET with no credentials of any kind."""
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (urllib.error.URLError, OSError):
        return 0, b""


def psql(sql: str) -> str:
    out = subprocess.run(
        ["docker", "exec", "-i", "candystore-postgres", "psql", "-U", "candystore", "-d", "candystore",
         "-At", "-F", "|", "-c", sql],
        capture_output=True, text=True, timeout=60,
    )
    if out.returncode != 0:
        raise RuntimeError(f"candystore query exited {out.returncode}")
    return out.stdout.strip()


def uuid_arg(value: str) -> str:
    if not UUID_RE.match(value):
        raise ValueError("not a uuid")
    return value


class Proof:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.checks: list[tuple[str, bool]] = []
        self.replies: list[dict] = []
        self.facts: list[dict] = []
        self.spool = Path(tempfile.mkdtemp(prefix="e2e-proof-spool-"))
        self.work = Path(tempfile.mkdtemp(prefix="e2e-proof-work-"))
        self.env = {**os.environ, "ARTIFACTS_COMMAND_SPOOL": str(self.spool)}
        self.nonce = uuid.uuid4().hex

    # ------------------------------------------------------------------ plumbing

    def check(self, label: str, ok: bool) -> bool:
        self.checks.append((label, bool(ok)))
        print(f"{'ok  ' if ok else 'FAIL'} {label}")
        return bool(ok)

    def count(self, rows: list[dict], command_id: str) -> int:
        return sum(1 for r in rows if r.get("causationid") == command_id)

    async def wait_for(self, predicate, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.5)
        return predicate()

    async def run(self, argv: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
        return await asyncio.to_thread(
            subprocess.run, argv, capture_output=True, text=True, timeout=timeout, env=self.env)

    async def systemctl(self, *verb: str) -> subprocess.CompletedProcess:
        return await asyncio.to_thread(
            subprocess.run, ["systemctl", "--user", *verb, self.args.unit], capture_output=True, text=True,
            timeout=150)

    async def unit_active(self) -> bool:
        return (await self.systemctl("is-active")).stdout.strip() == "active"

    async def publish(self, path: Path, name: str, timeout: float = 120) -> tuple[int, dict, str, str]:
        """(exit code, receipt, last stdout line, stderr). Receipt is {} when there is none."""
        cmd = [self.args.client_python, str(SKILL_SCRIPTS / "publish.py"), str(path), "--name", name,
               "--project", self.args.project]
        proc = await self.run(cmd, timeout)
        lines = proc.stdout.rstrip("\n").split("\n")
        receipt: dict = {}
        if proc.returncode == 0 and len(lines) > 1:
            try:
                receipt = json.loads("\n".join(lines[:-1]))
            except ValueError:
                receipt = {}
        return proc.returncode, receipt, lines[-1] if lines else "", proc.stderr

    def show(self, receipt: dict) -> None:
        keep = ("state", "command_id", "idempotency_key", "event_ids", "verified", "files", "entry_url",
                "date_index_url", "project_index_url")
        print("  receipt " + mask(json.dumps({k: receipt[k] for k in keep if k in receipt}, sort_keys=True)))

    # ------------------------------------------------------------------ checks

    def check_bytes(self, label: str, entry_url: str, files: dict[str, bytes], single: bool) -> None:
        base = entry_url.rsplit("/", 1)[0] + "/"
        for rel, raw in files.items():
            url = entry_url if single else base + "/".join(urllib.parse.quote(p) for p in rel.split("/"))
            status, body = anonymous_get(url)
            print(f"  GET {rel} status={status} sha256={sha(body)}")
            self.check(f"{label} {rel}: anonymous GET 200", status == 200)
            self.check(f"{label} {rel}: sha256 equals local ({sha(raw)[:12]})", sha(body) == sha(raw))

    async def check_fact_row(self, label: str, receipt: dict) -> None:
        key, cid = uuid_arg(receipt["idempotency_key"]), uuid_arg(receipt["command_id"])
        deadline = time.monotonic() + self.args.timeout
        row = ""
        while time.monotonic() < deadline and not row:
            row = await asyncio.to_thread(
                psql, "select producer, service, coalesce(causationid::text,''), coalesce(data->'origin'->>'basis','') "
                      f"from events where id = '{key}'")
            if not row:
                await asyncio.sleep(1)
        self.check(f"{label}: fact is in Candystore", bool(row))
        if row:
            producer, service, causation, basis = row.split("|")
            print(f"  candystore fact {key}: producer={producer} service={service} basis={basis}")
            self.check(f"{label}: producer and service artifact-service", producer == service == "artifact-service")
            self.check(f"{label}: basis artifact_service", basis == "artifact_service")
            self.check(f"{label}: causationid == command_id", causation == cid)

    async def fact_count(self, key: str) -> int:
        return int(await asyncio.to_thread(psql, f"select count(*) from events where id = '{uuid_arg(key)}'"))

    async def fact_for_command(self, cid: str) -> int:
        return int(await asyncio.to_thread(
            psql, f"select count(*) from events where causationid = '{uuid_arg(cid)}' "
                  "and type = 'bloodbank.project.artifact.published'"))

    def ledger_rows(self, cid: str) -> int:
        conn = sqlite3.connect(f"file:{SERVICE_DB}?mode=ro", uri=True, timeout=10)
        try:
            return conn.execute("select count(*) from ledger where command_id = ?", (uuid_arg(cid),)).fetchone()[0]
        finally:
            conn.close()

    # ------------------------------------------------------------------ steps

    async def publish_step(self, label: str, path: Path, name: str, files: dict[str, bytes], single: bool) -> dict | None:
        print(f"{label}: {name}")
        code, receipt, last, err = await self.publish(path, name)
        self.show(receipt)
        self.check(f"{label}: exit 0", code == 0)
        if code != 0 or not receipt:
            print(f"  stderr: {mask(err.strip()[:300])}")
            return None
        cid = uuid_arg(receipt["command_id"])
        self.check(f"{label}: state published", receipt.get("state") == "published" and receipt.get("ok") is True)
        self.check(f"{label}: URL is the last stdout line", last == receipt.get("entry_url"))
        self.check(f"{label}: event_ids[0] == idempotency_key", receipt.get("event_ids", [None])[0] == receipt["idempotency_key"])
        got_fact = await self.wait_for(lambda: self.count(self.facts, cid) >= 1, self.args.timeout)
        await asyncio.sleep(2)  # let a (wrong) second reply or fact arrive before counting
        replies = [r for r in self.replies if r.get("causationid") == cid]
        print(f"  replies for command_id: {len(replies)} states={[r['data']['state'] for r in replies]}; "
              f"facts on the bus: {self.count(self.facts, cid)}")
        self.check(f"{label}: exactly 1 reply for the command_id", len(replies) == 1)
        self.check(f"{label}: exactly 1 fact for the command_id", got_fact and self.count(self.facts, cid) == 1)
        await self.check_fact_row(label, receipt)
        self.check(f"{label}: Candystore holds 1 fact for the key", await self.fact_count(receipt["idempotency_key"]) == 1)
        self.check_bytes(label, receipt["entry_url"], files, single)
        return receipt

    async def duplicate_step(self, label: str, path: Path, name: str, first: dict) -> None:
        print(f"{label}: rerun of {name}")
        code, receipt, _, err = await self.publish(path, name)
        self.show(receipt)
        self.check(f"{label}: exit 0", code == 0)
        if code != 0 or not receipt:
            print(f"  stderr: {mask(err.strip()[:300])}")
            return
        cid = uuid_arg(receipt["command_id"])
        self.check(f"{label}: state duplicate", receipt.get("state") == "duplicate" and receipt.get("ok") is True)
        self.check(f"{label}: new command_id", cid != first["command_id"])
        self.check(f"{label}: same idempotency_key", receipt["idempotency_key"] == first["idempotency_key"])
        await asyncio.sleep(5)  # a wrong fact would show up by now
        replies = [r for r in self.replies if r.get("causationid") == cid]
        self.check(f"{label}: exactly 1 reply for the new command_id", len(replies) == 1)
        self.check(f"{label}: no fact on the bus for the new command_id", self.count(self.facts, cid) == 0)
        self.check(f"{label}: no Candystore fact for the new command_id", await self.fact_for_command(cid) == 0)
        self.check(f"{label}: Candystore still holds 1 fact for the key", await self.fact_count(receipt["idempotency_key"]) == 1)

    async def crash_step(self) -> None:
        print("K: crash and restart with the client spool")
        name = f"{self.args.tag}-crash"
        page = self.work / f"{name}.html"
        body = f"<!doctype html><meta charset=utf-8><title>crash {self.args.tag}</title><p>K {self.nonce}</p>\n".encode()
        page.write_bytes(body)
        stop = await self.systemctl("stop")
        self.check("K: unit stopped", stop.returncode == 0 and not await self.unit_active())
        code, receipt, last, err = await self.publish(page, name)
        started_at = time.monotonic()
        self.show(receipt)
        self.check("K: stopped-service publish exits 0", code == 0)
        if code != 0 or not receipt:
            print(f"  stderr: {mask(err.strip()[:300])}")
            await self.systemctl("start")
            return
        cid = uuid_arg(receipt["command_id"])
        self.check("K: receipt state pending, ok", receipt.get("state") == "pending" and receipt.get("ok") is True)
        self.check("K: URL printed as the last stdout line", last == receipt.get("entry_url"))
        entries = sorted(self.spool.glob("*.json"))
        print(f"  spool entries: {[e.stem for e in entries]}")
        self.check("K: spool holds exactly this command", [e.stem for e in entries] == [cid])
        try:
            pending = json.loads((await self.run([self.args.client_python, str(SKILL_SCRIPTS / "bus.py"), "--pending"])).stdout)
        except ValueError:
            pending = {}
        self.check("K: bus.py --pending lists it", [p.get("command_id") for p in pending.get("pending", [])] == [cid])
        status, _ = anonymous_get(receipt["entry_url"])
        self.check("K: URL is 404 while the service is down", status == 404)
        self.check("K: no reply and no fact yet", self.count(self.replies, cid) == 0 and self.count(self.facts, cid) == 0)

        start = await self.systemctl("start")
        self.check("K: unit started", start.returncode == 0)
        got = await self.wait_for(lambda: any(r.get("causationid") == cid and r["data"]["state"] in TERMINAL
                                              for r in self.replies), self.args.timeout)
        self.check("K: reply for the spooled command_id after start", got)
        got_fact = await self.wait_for(lambda: self.count(self.facts, cid) >= 1, self.args.timeout)
        self.check("K: fact for the spooled command_id after start", got_fact)
        replies = [r for r in self.replies if r.get("causationid") == cid]
        print(f"  after start: replies={len(replies)} states={[r['data']['state'] for r in replies]} "
              f"facts={self.count(self.facts, cid)}")
        self.check("K: reply state published", bool(replies) and replies[0]["data"]["state"] == "published")
        await self.check_fact_row("K", receipt)

        remaining = started_at + DEDUPE_WINDOW_S + 5 - time.monotonic()
        if remaining > 0:
            print(f"  waiting {remaining:.0f}s so the resend is outside the {DEDUPE_WINDOW_S}s stream dedupe window")
            await asyncio.sleep(remaining)
        replay = await self.run([self.args.client_python, str(SKILL_SCRIPTS / "bus.py"), "--replay"])
        try:
            out = json.loads(replay.stdout)
        except ValueError:
            out = {}
        print(f"  bus.py --replay exit={replay.returncode} ok={out.get('ok')}")
        self.check("K: bus.py --replay ok", replay.returncode == 0 and out.get("ok") is True)
        self.check("K: spool resolved (no entry, no .rejected)",
                   not list(self.spool.glob("*.json")) and not list((self.spool / ".rejected").glob("*.json")))
        replies = [r for r in self.replies if r.get("causationid") == cid]
        print(f"  replies for command_id after replay: {len(replies)} (original + stored-reply resend); "
              f"facts on the bus: {self.count(self.facts, cid)}")
        self.check("K: ledger holds exactly 1 row for the command_id", self.ledger_rows(cid) == 1)
        self.check("K: Candystore holds 1 fact for the key", await self.fact_count(receipt["idempotency_key"]) == 1)
        self.check("K: still exactly 1 fact on the bus for the command_id", self.count(self.facts, cid) == 1)
        self.check_bytes("K", receipt["entry_url"], {page.name: body}, single=True)

    async def parity_step(self) -> None:
        print("P: parity command leg")
        proc = await self.run(["/usr/bin/python3", "-I", str(PARITY), "--legs", "command", "--json",
                               "--no-metrics", "--no-state", "--command-spool", str(self.spool)])
        try:
            leg = json.loads(proc.stdout)["legs"]["command"]
        except (ValueError, KeyError):
            leg = {}
        print(f"  exit={proc.returncode} status={leg.get('status')} missing={leg.get('missing')} "
              f"expected={leg.get('expected')} pending_in_grace={leg.get('pending_in_grace')}")
        print(f"  detail {json.dumps(leg.get('detail', {}), sort_keys=True)}")
        self.check("P: parity command leg ok and missing 0", proc.returncode == 0 and leg.get("status") == "ok"
                   and leg.get("missing") == 0)

    # ------------------------------------------------------------------ run

    async def main(self) -> int:
        print(f"e2e proof tag={self.args.tag} unit={self.args.unit} project={self.args.project}")
        for suffix in ("page", "folder") + (() if self.args.skip_crash else ("crash",)):
            LEDGER.page(f"{self.args.tag}-{suffix}", project=self.args.project)
        if not await self.unit_active():
            print(f"FAIL unit {self.args.unit} is not active: start it first (see the unit header)")
            return 1
        nc = await nats.connect(self.args.nats_url, name="artifact-service-e2e-proof", connect_timeout=5)
        try:
            async def on_reply(msg) -> None:
                self.replies.append(json.loads(msg.data))

            async def on_fact(msg) -> None:
                self.facts.append(json.loads(msg.data))

            await nc.subscribe(REPLY_SUBJECT, cb=on_reply)
            await nc.subscribe(FACT_SUBJECT, cb=on_fact)
            await nc.flush()

            page = self.work / "page.html"
            page_bytes = (f"<!doctype html><meta charset=utf-8><title>E2E page</title>"
                          f"<p>naïve — 日本語 {self.args.tag} {self.nonce}</p>\n").encode()
            page.write_bytes(page_bytes)
            folder = self.work / "folder"
            (folder / "assets").mkdir(parents=True)
            folder_files = {
                "index.html": (f"<!doctype html><meta charset=utf-8><title>E2E folder</title>"
                               f"<link rel=stylesheet href=assets/style.css><p>F {self.nonce}</p>\n").encode(),
                "assets/style.css": b"body{font-family:sans-serif}\n",
                "assets/logo.png": b"\x89PNG\r\n\x1a\n" + os.urandom(2048),
            }
            for rel, raw in folder_files.items():
                (folder / rel).write_bytes(raw)

            page_name, folder_name = f"{self.args.tag}-page", f"{self.args.tag}-folder"
            first_a = await self.publish_step("A", page, page_name, {page.name: page_bytes}, single=True)
            first_f = await self.publish_step("F", folder, folder_name, folder_files, single=False)
            if first_a:
                await self.duplicate_step("D(A)", page, page_name, first_a)
            if first_f:
                await self.duplicate_step("D(F)", folder, folder_name, first_f)
            if self.args.skip_crash:
                print("K: skipped (--skip-crash)")
            else:
                try:
                    await self.crash_step()
                finally:
                    if not await self.unit_active():
                        await self.systemctl("start")
            await self.parity_step()
        finally:
            await nc.close()
            shutil.rmtree(self.spool, ignore_errors=True)
            shutil.rmtree(self.work, ignore_errors=True)
        LEDGER.sweep()
        self.check("cleanup: every probe deleted through the service and retired from the vault", LEDGER.all_clean())
        failed = [label for label, ok in self.checks if not ok]
        print(f"\n{len(self.checks) - len(failed)}/{len(self.checks)} checks ok")
        for label in failed:
            print(f"FAILED: {label}")
        return 0 if not failed else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--unit", default="bloodbank-artifact-service")
    ap.add_argument("--tag", default=datetime.now().strftime("e2e-%Y%m%d%H%M%S"),
                    help="prefix of the artifact names this run publishes")
    ap.add_argument("--project", default="bloodbank")
    ap.add_argument("--skip-crash", action="store_true", help="skip step K (stop/start, about 2.5 minutes)")
    ap.add_argument("--nats-url", default="nats://127.0.0.1:4222")
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--client-python", default="/usr/bin/python3",
                    help="interpreter for the client scripts (system python: they are stdlib-only)")
    args = ap.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", args.tag):
        ap.error("--tag must be lowercase letters, digits and hyphens")
    return asyncio.run(Proof(args).main())


if __name__ == "__main__":
    raise SystemExit(main())
