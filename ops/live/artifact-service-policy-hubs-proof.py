#!/usr/bin/env python3
"""Live policy + hubs proof for artifact-service on REAL MinIO (story 1.5).

Run it with the runtime up (real storage, started under `op run`). --no-masking keeps the readable
access key out of the blanked words; the hub token is read from ARTIFACT_SERVICE_HUB_TOKEN and is
never printed (URLs are shown with the hub file name masked):

  op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- \\
      python3 ops/live/artifact-service-policy-hubs-proof.py [--name N] [--timeout 60]

Sequence, each over the real bus and real MinIO:

  P   a 2-file page, options.index true -> published; the reply carries `indexes` (both URLs, the
      deterministic ones); the ANONYMOUS day and project hub bytes equal what the legacy
      publish.py build_indexes() renders for the current `delo` listing (its upload_bytes is
      patched to capture); both hubs are served text/html with the store's Cache-Control and list
      the page; the fact is in Candystore.
  E   a command holding a `.env` file -> rejected `credential_file`; the would-be URL is 404.
  K   a command whose notes.txt holds a PEM private-key header -> rejected `key_material`; 404.

It prints ids, states and digests only: never a token, a body or a presigned URL.
Needs nats-py and jsonschema (the mise python has them) and `mc` for the legacy listing.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import re
import sys
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import nats

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "services" / "artifact-service"))
from artifact_service.contract import (  # noqa: E402
    content_type_for,
    project_artifact_create_idempotency_key,
    project_artifact_manifest_sha256,
)
from core.validate import assert_contract, validate_envelope  # noqa: E402

PUBLISH_PY = Path.home() / "code" / "skillex" / "all-skills" / "artifacts" / "scripts" / "publish.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


# Reuse the 1.4 proof's bus constants and read helpers (it only imports nats at the top).
base = _load(REPO / "ops" / "live" / "artifact-service-store-proof.py", "store_proof_helpers")
COMMAND_SUBJECT, REPLY_SUBJECT, TERMINAL = base.COMMAND_SUBJECT, base.REPLY_SUBJECT, base.TERMINAL
PUBLIC_BASE, SLUG, ACTOR = base.PUBLIC_BASE, base.SLUG, base.ACTOR
iso, anonymous_get, candystore_row = base.iso, base.anonymous_get, base.candystore_row

MEDIA = {".html": "text/html", ".css": "text/css", ".txt": "text/plain", ".md": "text/markdown", ".bin": "application/octet-stream"}
PEM = "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nthis-is-not-a-real-key\n-----END OPENSSH PRIVATE KEY-----\n"


def build_command(name: str, files: dict[str, str], requested_at: datetime, url_date: str, *, index: bool) -> dict:
    entries = []
    for path, text in files.items():
        raw = text.encode("utf-8")
        entries.append(
            {
                "path": path,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
                "media_type": MEDIA.get(Path(path).suffix, "application/octet-stream"),
                "inline": {"encoding": "utf8", "data": text},
            }
        )
    command_id = str(uuid.uuid4())
    data = {
        "schema_version": 1,
        "project": {"slug": SLUG, "name": SLUG},
        "artifact": {
            "name": name,
            "kind": "page" if "index.html" in files else "folder",
            "audience": "internal",
            "title": "artifact-service policy and hubs proof",
            "entry": "index.html" if "index.html" in files else next(iter(files)),
            "url_date": url_date,
            "manifest_sha256": project_artifact_manifest_sha256(entries),
            "files": entries,
        },
        "options": {"index": index, "allow_link": []},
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


class Proof:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.checks: list[tuple[str, bool]] = []
        self.token = os.environ.get("ARTIFACT_SERVICE_HUB_TOKEN", "").strip()

    def mask(self, text: str) -> str:
        return text.replace(self.token, "<hub>") if self.token else text

    def check(self, label: str, ok: bool) -> bool:
        self.checks.append((label, bool(ok)))
        print(f"{'ok  ' if ok else 'FAIL'} {self.mask(label)}")
        return bool(ok)

    async def send(self, js, replies: asyncio.Queue, envelope: dict) -> dict | None:
        ack = await js.publish(
            COMMAND_SUBJECT,
            json.dumps(envelope).encode("utf-8"),
            headers={"Nats-Msg-Id": envelope["command_id"]},
        )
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

    def legacy_render(self, day: str) -> tuple[bytes, bytes] | None:
        """What publish.py build_indexes() would write for the current `delo` listing."""
        if not PUBLISH_PY.exists():
            print("  legacy publish.py is not on this machine")
            return None
        legacy = _load(PUBLISH_PY, "publish_legacy_for_hubs_proof")
        captured: list[tuple[str, bytes]] = []
        legacy.upload_bytes = lambda data, key, ctype: captured.append((key, data))
        if self.token:
            legacy.hub_token = lambda: self.token
        legacy.build_indexes(SLUG, day)
        return captured[0][1], captured[1][1]

    async def run(self) -> int:
        if not re.fullmatch(r"[0-9a-f]{12,64}", self.token):
            print("FAIL ARTIFACT_SERVICE_HUB_TOKEN is not set (run under op run)")
            return 1
        name = self.args.name
        now = datetime.now(timezone.utc)
        day = now.astimezone().strftime("%Y-%m-%d")
        nonce = uuid.uuid4().hex
        page_files = {
            "index.html": f"<!doctype html><meta charset=utf-8><title>Hubs proof</title><p>hubs proof {nonce}</p>\n",
            "assets/style.css": "body{font-family:sans-serif}\n",
        }
        env_files = {"index.html": f"<p>env {nonce}</p>\n", "deploy/.env.prod": f"TOKEN=proof-not-a-secret-{nonce}\n"}
        key_files = {"index.html": f"<p>key {nonce}</p>\n", "notes.txt": PEM}
        env_name, key_name = f"{name}-env", f"{name}-key"

        nc = await nats.connect(self.args.nats_url, name="artifact-service-policy-hubs-proof", connect_timeout=5)
        try:
            js = nc.jetstream()
            replies: asyncio.Queue = asyncio.Queue()

            async def on_reply(msg) -> None:
                await replies.put(json.loads(msg.data))

            await nc.subscribe(REPLY_SUBJECT, cb=on_reply)
            await nc.flush()

            print("P: a page with options.index true")
            env_p = build_command(name, page_files, now - timedelta(minutes=1), day, index=True)
            reply = await self.send(js, replies, env_p)
            self.check("P: terminal reply arrived", reply is not None)
            if reply is None:
                return 1
            print(f"  reply state={reply['data']['state']} id={reply['id']}")
            self.check("P: state published", reply["data"]["state"] == "published")
            indexes = reply["data"].get("indexes") or {}
            self.check("P: reply carries indexes", set(indexes) == {"date_index_url", "project_index_url"})
            hub = f"index-{self.token}.html"
            day_url = f"{PUBLIC_BASE}/projects/{SLUG}/{day}/{hub}"
            project_url = f"{PUBLIC_BASE}/projects/{SLUG}/{hub}"
            self.check("P: date_index_url is the deterministic day hub URL", indexes.get("date_index_url") == day_url)
            self.check("P: project_index_url is the deterministic project hub URL", indexes.get("project_index_url") == project_url)

            for path, text in page_files.items():
                status, _, body = anonymous_get(object_url(name, day, path))
                self.check(f"P: {path} anonymous GET 200 + sha256 == sent", status == 200 and body == text.encode())

            day_status, day_headers, day_body = anonymous_get(day_url)
            proj_status, proj_headers, proj_body = anonymous_get(project_url)
            print(f"  day hub status={day_status} sha256={hashlib.sha256(day_body).hexdigest()}")
            print(f"  project hub status={proj_status} sha256={hashlib.sha256(proj_body).hexdigest()}")
            self.check("P: day hub anonymous GET 200", day_status == 200)
            self.check("P: project hub anonymous GET 200", proj_status == 200)
            for label, headers in (("day", day_headers), ("project", proj_headers)):
                lower = {k.lower(): v for k, v in headers.items()}
                self.check(
                    f"P: {label} hub Content-Type {content_type_for('text/html')}",
                    lower.get("content-type", "").replace(" ", "").lower() == content_type_for("text/html").replace(" ", ""),
                )
                cache = lower.get("cache-control", "")
                self.check(f"P: {label} hub Cache-Control no-cache, no-transform", "no-cache" in cache and "no-transform" in cache)
            self.check(f"P: day hub lists the page ({name})", f'href="{name}/index.html"'.encode() in day_body)
            self.check("P: project hub links today's day hub", f'href="{day}/{hub}"'.encode() in proj_body)

            legacy = await asyncio.to_thread(self.legacy_render, day)
            if legacy is not None:
                print(f"  legacy day sha256={hashlib.sha256(legacy[0]).hexdigest()}")
                print(f"  legacy project sha256={hashlib.sha256(legacy[1]).hexdigest()}")
                self.check("P: day hub bytes == legacy build_indexes render", day_body == legacy[0])
                self.check("P: project hub bytes == legacy build_indexes render", proj_body == legacy[1])

            event_ids = reply["data"].get("event_ids") or []
            self.check("P: reply carries event_ids[0] == idempotency_key", event_ids[:1] == [env_p["idempotency_key"]])
            if event_ids:
                row = await asyncio.to_thread(candystore_row, event_ids[0], self.args.timeout)
                self.check("P: fact is in Candystore", row is not None)

            for label, code, nm, files, bad_path in (
                ("E", "credential_file", env_name, env_files, "deploy/.env.prod"),
                ("K", "key_material", key_name, key_files, "notes.txt"),
            ):
                print(f"{label}: {bad_path} must be refused ({code})")
                envelope = build_command(nm, files, now, day, index=True)
                reply = await self.send(js, replies, envelope)
                self.check(f"{label}: terminal reply arrived", reply is not None)
                if reply is None:
                    return 1
                error = reply["data"].get("error") or {}
                print(f"  reply state={reply['data']['state']} code={error.get('code')} id={reply['id']}")
                self.check(f"{label}: state rejected", reply["data"]["state"] == "rejected")
                self.check(f"{label}: error code {code}", error.get("code") == code)
                self.check(f"{label}: error is not retryable", error.get("retryable") is False)
                self.check(f"{label}: no event_ids, no indexes", not reply["data"].get("event_ids") and not reply["data"].get("indexes"))
                for path in files:
                    status, _, _ = anonymous_get(object_url(nm, day, path))
                    print(f"  GET {path} status={status}")
                    self.check(f"{label}: would-be URL for {path} is 404", status == 404)
        finally:
            await nc.close()
        failed = [label for label, ok in self.checks if not ok]
        print(f"\n{len(self.checks) - len(failed)}/{len(self.checks)} checks ok")
        for label in failed:
            print(f"FAILED: {self.mask(label)}")
        return 0 if not failed else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--nats-url", default="nats://127.0.0.1:4222")
    ap.add_argument("--name", default="artifact-service-policy-hubs-proof")
    ap.add_argument("--timeout", type=float, default=60.0)
    return asyncio.run(Proof(ap.parse_args()).run())


if __name__ == "__main__":
    raise SystemExit(main())
