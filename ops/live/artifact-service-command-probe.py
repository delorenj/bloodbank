#!/usr/bin/env python3
"""Live bus probe for artifact-service: one artifact.create through ``bin/bb-emit``, the reply,
and the fact.

Sends one command (slug ``bloodbank``, name ``artifact-service-bus-smoke``, content carries a
per-run nonce so every run is a fresh ``published``), waits for the reply whose ``causationid``
equals the command_id, then fetches the fact from BLOODBANK_EVENTS by the reply's
``event_ids[0]``. Prints ids, states and subjects only (never a body) and exits non-zero on any
unmet check. The unit must be running (``--fake-storage`` until story 1.4). Reusable by the 1.4,
1.6 and 1.7 live proofs: ``--name`` and ``--expect`` select another artifact and outcome.

Needs nats-py and jsonschema (the mise python has both).

  python3 ops/live/artifact-service-command-probe.py [--timeout 30]
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import nats

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO / "services" / "artifact-service"))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the probe removes the page it published)
from artifact_service.contract import project_artifact_manifest_sha256  # noqa: E402

REPLY_SUBJECT = "bloodbank.rpy.project.artifact.create"
FACT_SUBJECT = "bloodbank.evt.project.artifact.published"
COMMAND_SUBJECT = "bloodbank.cmd.project.artifact.create"
TERMINAL = {"published", "duplicate", "superseded", "rejected", "failed"}
LEDGER = ProbeLedger(at_exit=True)
ACTOR = {"type": "service", "agent_id": "bloodbank.skill.artifacts", "cli": None, "provider": None, "model": None}


def build_data(name: str, nonce: str) -> dict:
    page = f"<!doctype html><title>artifact-service bus smoke</title><p>nonce {nonce}</p>\n"
    raw = page.encode("utf-8")
    now = datetime.now(timezone.utc)
    files = [
        {
            "path": "index.html",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
            "media_type": "text/html",
            "inline": {"encoding": "utf8", "data": page},
        }
    ]
    return {
        "schema_version": 1,
        "project": {"slug": "bloodbank", "name": "bloodbank"},
        "artifact": {
            "name": name,
            "kind": "page",
            "audience": "internal",
            "title": "artifact-service bus smoke",
            "entry": "index.html",
            "url_date": now.astimezone().strftime("%Y-%m-%d"),
            "manifest_sha256": project_artifact_manifest_sha256(files),
            "files": files,
        },
        "options": {"index": False, "allow_link": []},
        "origin": {
            "tool": "publish.py",
            "machine": "big-chungus",
            "requested_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
        },
    }


def emit(data: dict, command_id: str, host: str, port: int) -> dict:
    proc = subprocess.run(
        [
            sys.executable, str(REPO / "bin" / "bb-emit"),
            "--kind", "command", "--type", "bloodbank.project.artifact.create",
            "--source", "urn:33god:skill:artifacts", "--producer", "artifacts-skill", "--service", "artifacts",
            "--actor", json.dumps(ACTOR), "--command-id", command_id,
            "--data", json.dumps(data), "--print-ids", "--strict", "--host", host, "--port", str(port),
        ],
        capture_output=True, text=True, timeout=30,
    )
    if proc.returncode != 0:
        raise SystemExit(f"bb-emit failed (rc={proc.returncode}): {proc.stderr.strip().splitlines()[-1:]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


async def find_fact(nc, event_id: str, timeout: float) -> dict | None:
    """Walk BLOODBANK_EVENTS backwards from its tail until the fact with this id turns up."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        info = json.loads((await nc.request("$JS.API.STREAM.INFO.BLOODBANK_EVENTS", b"", timeout=10)).data)
        tail = info["state"]["last_seq"]
        for seq in range(tail, max(tail - 300, 0), -1):
            got = json.loads((await nc.request(
                "$JS.API.STREAM.MSG.GET.BLOODBANK_EVENTS", json.dumps({"seq": seq}).encode(), timeout=10)).data)
            msg = got.get("message")
            if not msg or msg["subject"] != FACT_SUBJECT:
                continue
            doc = json.loads(base64.b64decode(msg["data"]))
            if doc.get("id") == event_id:
                return doc
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(1)


async def probe(args: argparse.Namespace) -> int:
    checks: list[tuple[str, bool]] = []

    def check(label: str, ok: bool) -> None:
        checks.append((label, bool(ok)))
        print(f"{'ok  ' if ok else 'FAIL'} {label}")

    nc = await nats.connect(f"nats://{args.host}:{args.port}", name="artifact-service-command-probe", connect_timeout=5)
    try:
        command_id = str(uuid.uuid4())
        replies: asyncio.Queue = asyncio.Queue()

        async def on_reply(msg) -> None:
            doc = json.loads(msg.data)
            if doc.get("causationid") == command_id:
                await replies.put(doc)

        await nc.subscribe(REPLY_SUBJECT, cb=on_reply)
        await nc.flush()

        data = build_data(args.name, uuid.uuid4().hex)
        # registered before the send: the sweep deletes through the service, and `absent` (nothing published) is clean
        LEDGER.page(args.name, project=data["project"]["slug"], date=data["artifact"]["url_date"])
        ids = emit(data, command_id, args.host, args.port)
        print(f"command_id      {ids['command_id']}")
        print(f"idempotency_key {ids['idempotency_key']}")
        print(f"subject         {ids['subject']}")
        check("command subject", ids["subject"] == COMMAND_SUBJECT)

        reply = None
        end = asyncio.get_running_loop().time() + args.timeout
        while asyncio.get_running_loop().time() < end:
            try:
                candidate = await asyncio.wait_for(replies.get(), timeout=1)
            except asyncio.TimeoutError:
                continue
            if candidate["data"]["state"] in TERMINAL:
                reply = candidate
                break
        check("terminal reply arrived", reply is not None)
        if reply is None:
            return 1
        state = reply["data"]["state"]
        print(f"reply state     {state}")
        print(f"reply subject   {reply['subject']}")
        print(f"reply id        {reply['id']}")
        check("reply subject", reply["subject"] == REPLY_SUBJECT)
        check("reply causationid == command_id", reply["causationid"] == command_id)
        check(f"reply state is {args.expect}", state == args.expect)

        if args.expect == "published":
            event_ids = reply["data"].get("event_ids") or []
            check("reply carries event_ids[0]", bool(event_ids))
            if event_ids:
                print(f"fact id         {event_ids[0]}")
                fact = await find_fact(nc, event_ids[0], args.timeout)
                check("fact found in BLOODBANK_EVENTS", fact is not None)
                if fact is not None:
                    check("fact type", fact["type"] == "bloodbank.project.artifact.published")
                    check("fact causationid == command_id", fact["causationid"] == command_id)
                    check("fact basis artifact_service", fact["data"]["origin"]["basis"] == "artifact_service")
    finally:
        await nc.close()
        LEDGER.sweep()
    check("cleanup: the probe page is deleted through the service and retired from the vault", LEDGER.all_clean())
    return 0 if all(ok for _, ok in checks) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4222)
    ap.add_argument("--name", default="artifact-service-bus-smoke")
    ap.add_argument("--expect", default="published", choices=sorted(TERMINAL))
    ap.add_argument("--timeout", type=float, default=30.0)
    return asyncio.run(probe(ap.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
