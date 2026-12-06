#!/usr/bin/env python3
"""Live store proof for artifact-service on REAL MinIO (story 1.4). Reusable by 1.5, 1.6 and 1.7.

Run it with the runtime up (real storage, i.e. started under `op run`). Use --no-masking: the
access key is the readable user name `artifact-service`, which op would otherwise blank out of
the transcript:

  op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- \\
      python3 ops/live/artifact-service-store-proof.py [--name N] [--timeout 60]

It builds contract-valid commands (assert_contract + validate_envelope), publishes them with
``js.publish`` (``Nats-Msg-Id`` = command_id, optional ``Bb-Resend``), and runs the sequence

  A   2 files (non-ASCII html + css)           -> published
  A2  1 file, newer requested_at (fewer files) -> published; the stale css key is gone (404)
  B   other bytes, OLDER requested_at, Bb-Resend: 1 -> superseded; the objects still hold A2's bytes

After each send it checks the reply state, the anonymous GET (sha256, Content-Type, Cache-Control,
no BOM), the fact (id == idempotency_key; producer, service, basis, causationid; present in
Candystore). With ARTIFACT_SERVICE_S3_ACCESS_KEY / _SECRET_KEY in the env (op run supplies them)
it also proves the credential's scope: a put to `artifact-staging` is denied (`share` joined the grant in story 2.3), and the access key differs from
the `delo` mc alias. It prints ids, states and digests only: never a secret or a body.

Needs nats-py, jsonschema and (for the scope check) boto3: the mise python has all three.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import nats

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
sys.path.insert(0, str(REPO / "services" / "artifact-service"))
from artifact_service.contract import (  # noqa: E402
    content_type_for,
    project_artifact_create_idempotency_key,
    project_artifact_manifest_sha256,
)
from core.validate import assert_contract, validate_envelope  # noqa: E402

REPLY_SUBJECT = "bloodbank.rpy.project.artifact.create"
COMMAND_SUBJECT = "bloodbank.cmd.project.artifact.create"
TERMINAL = {"published", "duplicate", "superseded", "rejected", "failed"}
PUBLIC_BASE = os.environ.get("ARTIFACT_SERVICE_PUBLIC_BASE", "https://s3.delo.sh").rstrip("/")
SLUG = "bloodbank"
ACTOR = {"type": "service", "agent_id": "bloodbank.skill.artifacts", "cli": None, "provider": None, "model": None}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MEDIA = {".html": "text/html", ".css": "text/css"}


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_command(name: str, files: dict[str, str], requested_at: datetime, url_date: str) -> dict:
    entries = []
    for path, text in files.items():
        raw = text.encode("utf-8")
        entries.append(
            {
                "path": path,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
                "media_type": MEDIA[Path(path).suffix],
                "inline": {"encoding": "utf8", "data": text},
            }
        )
    command_id = str(uuid.uuid4())
    data = {
        "schema_version": 1,
        "project": {"slug": SLUG, "name": SLUG},
        "artifact": {
            "name": name,
            "kind": "page",
            "audience": "internal",
            "title": "artifact-service store proof",
            "entry": "index.html",
            "url_date": url_date,
            "manifest_sha256": project_artifact_manifest_sha256(entries),
            "files": entries,
        },
        "options": {"index": False, "allow_link": []},
        "origin": {"tool": "publish.py", "machine": "big-chungus", "requested_at": iso(requested_at)},
    }
    envelope = {
        "specversion": "1.0",
        "id": command_id,
        "source": "urn:33god:skill:artifacts",
        "type": "bloodbank.project.artifact.create",
        "subject": COMMAND_SUBJECT,
        "time": iso(datetime.now(timezone.utc)),
        "datacontenttype": "application/json",
        "dataschema": "apicurio://holyfields/bloodbank.project.artifact.create/versions/1",
        "correlationid": command_id,
        "causationid": None,
        "producer": "artifacts-skill",
        "service": "artifacts",
        "domain": "project",
        "kind": "command",
        "schemaref": "bloodbank.project.artifact.create.v1",
        "actor": ACTOR,
        "ordering_key": f"project:{SLUG}",
        "command_id": command_id,
        "idempotency_key": project_artifact_create_idempotency_key(data),
        "delivery": "single_consumer",
        "data": data,
    }
    assert_contract(envelope)
    validate_envelope(envelope)
    return envelope


def object_url(name: str, url_date: str, path: str) -> str:
    parts = [SLUG, url_date, name, *path.split("/")]
    return f"{PUBLIC_BASE}/projects/" + "/".join(urllib.parse.quote(p) for p in parts)


def anonymous_get(url: str) -> tuple[int, dict, bytes]:
    """A plain GET with no credentials of any kind."""
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), b""


def candystore_row(event_id: str, timeout: float) -> tuple[str, str, str, str] | None:
    assert UUID_RE.match(event_id), "event id is not a uuid"
    sql = (
        "select producer, service, coalesce(causationid::text,''), coalesce(data->'origin'->>'basis','') "
        f"from events where id = '{event_id}'"
    )
    deadline = time.monotonic() + timeout
    while True:
        out = subprocess.run(
            ["docker", "exec", "-i", "candystore-postgres", "psql", "-U", "candystore", "-d", "candystore",
             "-At", "-F", "|", "-c", sql],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip()
        if out:
            producer, service, causation, basis = out.split("|")
            return producer, service, causation, basis
        if time.monotonic() >= deadline:
            return None
        time.sleep(1)


def mc_alias_access_key(alias: str = "delo") -> str | None:
    try:
        config = json.loads((Path.home() / ".mc" / "config.json").read_text())
        return config["aliases"][alias]["accessKey"]
    except (OSError, KeyError, ValueError):
        return None


class Proof:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.checks: list[tuple[str, bool]] = []

    def check(self, label: str, ok: bool) -> bool:
        self.checks.append((label, bool(ok)))
        print(f"{'ok  ' if ok else 'FAIL'} {label}")
        return bool(ok)

    async def send(self, js, replies: asyncio.Queue, envelope: dict, resend: bool = False) -> dict | None:
        headers = {"Nats-Msg-Id": envelope["command_id"]}
        if resend:
            headers["Bb-Resend"] = "1"
        ack = await js.publish(COMMAND_SUBJECT, json.dumps(envelope).encode("utf-8"), headers=headers)
        print(f"  sent command_id={envelope['command_id']} key={envelope['idempotency_key']} stream_seq={ack.seq}")
        deadline = asyncio.get_running_loop().time() + self.args.timeout
        while asyncio.get_running_loop().time() < deadline:
            try:
                reply = await asyncio.wait_for(replies.get(), timeout=1)
            except asyncio.TimeoutError:
                continue
            if reply.get("causationid") == envelope["command_id"] and reply["data"]["state"] in TERMINAL:
                return reply
        return None

    def check_objects(self, name: str, url_date: str, files: dict[str, str]) -> None:
        for path, text in files.items():
            raw = text.encode("utf-8")
            status, headers, body = anonymous_get(object_url(name, url_date, path))
            lower = {k.lower(): v for k, v in headers.items()}
            print(f"  GET {path} status={status} sha256={hashlib.sha256(body).hexdigest()}")
            self.check(f"{path}: anonymous GET 200", status == 200)
            self.check(f"{path}: sha256 == sent bytes", hashlib.sha256(body).hexdigest() == hashlib.sha256(raw).hexdigest())
            self.check(f"{path}: no BOM", not body.startswith(b"\xef\xbb\xbf"))
            self.check(
                f"{path}: Content-Type {content_type_for(MEDIA[Path(path).suffix])}",
                lower.get("content-type", "").replace(" ", "").lower()
                == content_type_for(MEDIA[Path(path).suffix]).replace(" ", ""),
            )
            cache = lower.get("cache-control", "")
            self.check(f"{path}: Cache-Control no-cache, no-transform", "no-cache" in cache and "no-transform" in cache)

    async def check_fact(self, envelope: dict, reply: dict) -> None:
        event_ids = reply["data"].get("event_ids") or []
        self.check("reply carries event_ids[0]", bool(event_ids))
        if not event_ids:
            return
        fact_id = event_ids[0]
        print(f"  fact id {fact_id}")
        self.check("fact id == idempotency_key", fact_id == envelope["idempotency_key"])
        row = await asyncio.to_thread(candystore_row, fact_id, self.args.timeout)
        self.check("fact is in Candystore", row is not None)
        if row is not None:
            producer, service, causation, basis = row
            self.check("fact producer artifact-service", producer == "artifact-service")
            self.check("fact service artifact-service", service == "artifact-service")
            self.check("fact basis artifact_service", basis == "artifact_service")
            self.check("fact causationid == command_id", causation == envelope["command_id"])

    def check_scope(self) -> None:
        access = os.environ.get("ARTIFACT_SERVICE_S3_ACCESS_KEY", "")
        secret = os.environ.get("ARTIFACT_SERVICE_S3_SECRET_KEY", "")
        if not access or not secret:
            print("skip scope checks: ARTIFACT_SERVICE_S3_ACCESS_KEY / _SECRET_KEY not set (run under op run)")
            return
        print("scope:")
        admin = mc_alias_access_key()
        self.check("access key differs from the delo alias", admin is not None and access != admin)
        from artifact_service.adapters.s3_store import make_client

        client = make_client(os.environ)
        key = f"{SLUG}/store-proof-scope/{uuid.uuid4().hex}.txt"
        try:
            client.put_object(Bucket="artifact-staging", Key=key, Body=b"scope probe", ContentType="text/plain")
        except Exception as exc:  # botocore ClientError: the grant must refuse it
            code = ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", type(exc).__name__)
            print(f"  put to artifact-staging refused: {code}")
            self.check("put to artifact-staging is denied", code in {"AccessDenied", "403"})
        else:
            try:
                client.delete_object(Bucket="artifact-staging", Key=key)
            except Exception:
                pass
            self.check("put to artifact-staging is denied", False)

    async def run(self) -> int:
        name = self.args.name
        now = datetime.now(timezone.utc)
        url_date = now.astimezone().strftime("%Y-%m-%d")
        LEDGER.page(name, project=SLUG, date=url_date)
        nonce = uuid.uuid4().hex
        a_files = {
            "index.html": (
                "<!doctype html><meta charset=utf-8><title>Café proof</title>"
                f"<link rel=stylesheet href=assets/style.css><p>naïve — 日本語 A {nonce}</p>\n"
            ),
            "assets/style.css": "body{font-family:sans-serif}\nbody::after{content:'✓'}\n",
        }
        a2_files = {"index.html": f"<!doctype html><meta charset=utf-8><title>Café proof</title><p>A2 {nonce}</p>\n"}
        b_files = {"index.html": f"<!doctype html><meta charset=utf-8><title>Late</title><p>B must never land {nonce}</p>\n"}

        nc = await nats.connect(
            self.args.nats_url, name="artifact-service-store-proof", connect_timeout=5
        )
        try:
            js = nc.jetstream()
            replies: asyncio.Queue = asyncio.Queue()

            async def on_reply(msg) -> None:
                await replies.put(json.loads(msg.data))

            await nc.subscribe(REPLY_SUBJECT, cb=on_reply)
            await nc.flush()

            print("A: two files, non-ASCII html + css")
            env_a = build_command(name, a_files, now - timedelta(minutes=2), url_date)
            reply = await self.send(js, replies, env_a)
            self.check("A: terminal reply arrived", reply is not None)
            if reply is None:
                return 1
            print(f"  reply state={reply['data']['state']} id={reply['id']}")
            self.check("A: state published", reply["data"]["state"] == "published")
            self.check("A: reply causationid == command_id", reply["causationid"] == env_a["command_id"])
            self.check_objects(name, url_date, a_files)
            await self.check_fact(env_a, reply)

            print("A2: one file, newer requested_at (fewer files)")
            env_a2 = build_command(name, a2_files, now - timedelta(minutes=1), url_date)
            reply = await self.send(js, replies, env_a2)
            self.check("A2: terminal reply arrived", reply is not None)
            if reply is None:
                return 1
            print(f"  reply state={reply['data']['state']} id={reply['id']}")
            self.check("A2: state published", reply["data"]["state"] == "published")
            self.check_objects(name, url_date, a2_files)
            status, _, _ = anonymous_get(object_url(name, url_date, "assets/style.css"))
            print(f"  GET assets/style.css status={status}")
            self.check("A2: stale assets/style.css is gone (404)", status == 404)
            await self.check_fact(env_a2, reply)

            print("B: late resend (older requested_at, Bb-Resend: 1, other bytes)")
            env_b = build_command(name, b_files, now - timedelta(minutes=30), url_date)
            reply = await self.send(js, replies, env_b, resend=True)
            self.check("B: terminal reply arrived", reply is not None)
            if reply is None:
                return 1
            print(f"  reply state={reply['data']['state']} id={reply['id']}")
            self.check("B: state superseded", reply["data"]["state"] == "superseded")
            self.check("B: no event_ids on a superseded reply", not reply["data"].get("event_ids"))
            self.check_objects(name, url_date, a2_files)  # still A2's bytes
            status, _, _ = anonymous_get(object_url(name, url_date, "assets/style.css"))
            self.check("B: stale assets/style.css still 404", status == 404)
        finally:
            await nc.close()
        self.check_scope()
        LEDGER.sweep()
        self.check("cleanup: the probe page is deleted through the service and retired from the vault", LEDGER.all_clean())
        failed = [label for label, ok in self.checks if not ok]
        print(f"\n{len(self.checks) - len(failed)}/{len(self.checks)} checks ok")
        for label in failed:
            print(f"FAILED: {label}")
        return 0 if not failed else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--nats-url", default="nats://127.0.0.1:4222")
    ap.add_argument("--name", default="artifact-service-store-proof")
    ap.add_argument("--timeout", type=float, default=60.0)
    return asyncio.run(Proof(ap.parse_args()).run())


if __name__ == "__main__":
    raise SystemExit(main())
