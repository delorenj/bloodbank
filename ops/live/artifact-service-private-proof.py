#!/usr/bin/env python3
"""Live private-host proof for artifact-service (story 5.1). Reusable by 5.2 (the sidecar is the private
producer) and any later change to the private path: one `audience: private` command through
``bin/bb-emit``, proven on every surface that must, or must not, hold it.

Run it with BOTH units running the story 5.1 code (real MinIO, NATS, Candystore, the vault):
bloodbank-artifact-service and bloodbank-artifact-vault-projector (the loop-clone bridge drop-ins until
the story lands). It drives the real contract end to end and only observes:

  ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-private-proof.py \\
      [--tag private-<stamp>] [--timeout 90] [--no-scope] [--no-vault]

Steps (a core NATS subscription to the reply and fact subjects is open for the whole run):

  A  private page     -> `published`; reply and fact carry host minio-private and NO entry_url, url_date,
                         share_token_sha256 or indexes; no URL-shaped or bucket string anywhere on the wire
  B  storage          -> objects exist at artifact-private/<slug>/<name>/<path> and equal the source sha256
                         through an AUTHENTICATED get (the service credential); the listing of that prefix is
                         exactly the files; an ANONYMOUS GET of every key is 403; so is an anonymous bucket
                         list and an anonymous PUT; `mc anonymous get` says private
  C  no hub           -> the projects hub index objects of the slug are unchanged by the command and the
                         private bucket holds no index-* object
  D  republish        -> the same bytes under a new command_id: `duplicate`, same idempotency key and fact id,
                         no second fact; other bytes under the same name: `published`, the same artifact_id,
                         the stale object pruned
  V  vault            -> the projector wrote <vault>/<project dir>/<date>/<name>/ (bytes equal) and a
                         <name>.md pointer note with host minio-private and NO URL, no entry_url, no s3://,
                         no bucket name (skipped with --no-vault)
  S  credentials      -> the service credential: put, list, get, delete in artifact-private; the projector
                         credential (its own item): get and list in artifact-private, and refused put, delete,
                         a list of projects and of share, and a put to projects, share and artifact-staging;
                         the attached policies equal the committed files; the projector user has exactly its
                         one policy. Needs boto3, mc (alias delo) and `op`; skipped with --no-scope.
  L  leak             -> neither credential's secret is in any reply, fact, Candystore row or unit journal line
                         since the run started

It prints ids, states, digests and counts only: never a secret, a body or a credential. Exit 1 when any
check fails. Needs nats-py (the mise python has it), boto3, docker (Candystore psql), systemctl/journalctl.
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
from datetime import datetime, timezone
from pathlib import Path

import nats

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rootbg  # noqa: E402  break-glass root for `mc admin` (story 5.5: `delo` is agent-general)

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
sys.path.insert(0, str(REPO / "services" / "artifact-service"))
from artifact_service.contract import project_artifact_manifest_sha256  # noqa: E402

POLICY_DIR = Path.home() / "docker" / "stacks" / "persistence" / "minio" / "policies"
REPLY_SUBJECT = "bloodbank.rpy.project.artifact.create"
FACT_SUBJECT = "bloodbank.evt.project.artifact.published"
PUBLIC = "https://s3.delo.sh"
BUCKET = "artifact-private"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ACTOR = {"type": "service", "agent_id": "bloodbank.skill.artifacts", "cli": None, "provider": None, "model": None}
SERVICE_CRED = {"ARTIFACT_SERVICE_S3_ACCESS_KEY": "op://DeLoSecrets/pu2opum6bnvhqln5d3ucgjjbva/username",
                "ARTIFACT_SERVICE_S3_SECRET_KEY": "op://DeLoSecrets/pu2opum6bnvhqln5d3ucgjjbva/credential"}
PROJECTOR_CRED = {"ARTIFACT_SERVICE_S3_ACCESS_KEY": "op://DeLoSecrets/2azj69rbv4w5e46jk5vaz8e4s2/username",
                  "ARTIFACT_SERVICE_S3_SECRET_KEY": "op://DeLoSecrets/2azj69rbv4w5e46jk5vaz8e4s2/credential"}
SERVICE_POLICIES = ("artifact-service-projects-rw", "artifact-service-staging-ro", "artifact-service-share-rw",
                    "artifact-service-private-rw")
PROJECTOR_POLICIES = ("artifact-vault-projector-private-ro",)
UNITS = ("bloodbank-artifact-service", "bloodbank-artifact-vault-projector")
URLISH = re.compile(r"https?://|s3://|s3\.delo\.sh|artifact-private|entry_url", re.I)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def anonymous(url: str, method: str = "GET", data: bytes | None = None) -> int:
    """The status of a request with no credentials of any kind (0 when unreachable)."""
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"}, method=method, data=data)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, OSError):
        return 0


def op_read(ref: str) -> str:
    out = subprocess.run(["op", "read", ref], capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError("op read failed")
    return out.stdout.strip()


def canon(policy: dict) -> dict:
    def lst(value):
        return sorted([value] if isinstance(value, str) else value)

    return {**policy, "Statement": [{**st, **{k: lst(st[k]) for k in ("Action", "Resource") if k in st}}
                                    for st in policy["Statement"]]}


def mc_json(*args: str) -> dict:
    out = rootbg.mc([*args, "--json"], timeout=60, text=True)  # admin calls: break-glass root, not `delo`
    return json.loads(out.stdout.splitlines()[0]) if out.stdout.strip() else {}


def error_code(exc: Exception) -> str:
    return ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", type(exc).__name__)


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
        self.checks: list[tuple[str, bool]] = []
        self.replies: list[dict] = []
        self.facts: list[dict] = []
        self.started = time.time()
        self.nonce = uuid.uuid4().hex
        self.name = f"{args.tag}-page"
        self.secrets: list[str] = []

    def check(self, label: str, ok: bool) -> bool:
        self.checks.append((label, bool(ok)))
        print(f"{'ok  ' if ok else 'FAIL'} {label}")
        return bool(ok)

    # ------------------------------------------------------------------ plumbing

    def files(self, version: int) -> dict[str, bytes]:
        index = (f"<!doctype html><meta charset=utf-8><title>Private proof v{version}</title>"
                 f"<link rel=stylesheet href=assets/style.css><p>naïve — 日本語 {self.nonce} v{version}</p>\n")
        out = {"index.html": index.encode()}
        if version == 1:
            out["assets/style.css"] = b"body{font-family:sans-serif}\n"
        return out

    def build_data(self, files: dict[str, bytes], requested_at: datetime) -> dict:
        entries = [{"path": p, "sha256": sha(raw), "bytes": len(raw),
                    "media_type": "text/html" if p.endswith(".html") else "text/css",
                    "inline": {"encoding": "utf8", "data": raw.decode()}} for p, raw in sorted(files.items())]
        return {
            "schema_version": 1,
            "project": {"slug": self.args.project, "name": self.args.project},
            "artifact": {"name": self.name, "kind": "page", "audience": "private",
                         "title": "Private host proof (story 5.1)", "entry": "index.html",
                         "manifest_sha256": project_artifact_manifest_sha256(entries), "files": entries},
            "options": {"index": True, "allow_link": []},
            "origin": {"tool": "publish.py", "machine": "big-chungus",
                       "requested_at": requested_at.isoformat(timespec="seconds").replace("+00:00", "Z")},
        }

    def emit(self, data: dict, command_id: str) -> dict:
        host, _, port = self.args.nats_url.removeprefix("nats://").partition(":")
        proc = subprocess.run(
            [sys.executable, str(REPO / "bin" / "bb-emit"), "--kind", "command", "--type",
             "bloodbank.project.artifact.create", "--source", "urn:33god:skill:artifacts", "--producer",
             "artifacts-skill", "--service", "artifacts", "--actor", json.dumps(ACTOR), "--command-id", command_id,
             "--data", json.dumps(data), "--print-ids", "--strict", "--host", host, "--port", port or "4222"],
            capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            print(f"FAIL bb-emit rc={proc.returncode}: {proc.stderr.strip().splitlines()[-1:]}")
            return {}
        return json.loads(proc.stdout.strip().splitlines()[-1])

    async def wait_for(self, predicate, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.5)
        return predicate()

    def reply_for(self, cid: str) -> dict | None:
        return next((r for r in self.replies if r.get("causationid") == cid), None)

    def facts_for(self, cid: str) -> list[dict]:
        return [f for f in self.facts if f.get("causationid") == cid]

    async def send(self, label: str, files: dict[str, bytes], requested_at: datetime) -> tuple[str, dict | None]:
        cid = str(uuid.uuid4())
        ids = await asyncio.to_thread(self.emit, self.build_data(files, requested_at), cid)
        self.check(f"{label}: command accepted by bb-emit on the command subject",
                   ids.get("subject") == "bloodbank.cmd.project.artifact.create")
        await self.wait_for(lambda: self.reply_for(cid) is not None, self.args.timeout)
        reply = self.reply_for(cid)
        print(f"  {label}: command_id={cid} reply_state={(reply or {}).get('data', {}).get('state')} "
              f"key={ids.get('idempotency_key')}")
        return cid, reply

    def storage_client(self, refs: dict[str, str]):
        from artifact_service.adapters.s3_store import make_client

        env = {k: op_read(ref) for k, ref in refs.items()}
        self.secrets.append(env["ARTIFACT_SERVICE_S3_SECRET_KEY"])
        return make_client(env)

    # ------------------------------------------------------------------ steps

    def wire_is_url_free(self, label: str, reply: dict, fact: dict | None) -> None:
        r_art = (reply.get("data") or {}).get("artifact") or {}
        self.check(f"{label}: reply host is minio-private", r_art.get("host") == "minio-private")
        for key in ("entry_url", "url_date", "share_token_sha256"):
            self.check(f"{label}: reply has no {key}", key not in r_art)
        self.check(f"{label}: reply has no indexes", "indexes" not in reply["data"])
        if fact is not None:
            f_art = fact["data"]["artifact"]
            self.check(f"{label}: fact host is minio-private", f_art.get("host") == "minio-private")
            for key in ("entry_url", "url_date", "share_token_sha256"):
                self.check(f"{label}: fact has no {key}", key not in f_art)
        wire = json.dumps(reply) + json.dumps(fact or {})
        self.check(f"{label}: no URL, locator or bucket name anywhere on the wire", not URLISH.search(wire))

    def hub_snapshot(self) -> dict[str, str]:
        """name -> size@mtime of the slug's top-level index-* hub objects in projects."""
        out = subprocess.run(["mc", "ls", "--json", f"delo/projects/{self.args.project}/"],
                             capture_output=True, text=True, timeout=60).stdout
        snap = {}
        for line in out.splitlines():
            row = json.loads(line)
            if row.get("key", "").startswith("index-"):
                snap[row["key"]] = f"{row.get('size')}@{row.get('lastModified')}"
        return snap

    async def step_a_b_c(self) -> tuple[str, dict | None]:
        print("A: a private page through the one door")
        hubs_before = await asyncio.to_thread(self.hub_snapshot)
        files = self.files(1)
        cid, reply = await self.send("A", files, datetime.now(timezone.utc))
        if not self.check("A: a terminal reply arrived", reply is not None):
            return cid, None
        self.check("A: state published", reply["data"]["state"] == "published")
        await self.wait_for(lambda: len(self.facts_for(cid)) >= 1, self.args.timeout)
        await asyncio.sleep(2)
        facts = self.facts_for(cid)
        self.check("A: exactly 1 reply and 1 fact for the command_id",
                   sum(1 for r in self.replies if r.get("causationid") == cid) == 1 and len(facts) == 1)
        self.wire_is_url_free("A", reply, facts[0] if facts else None)

        print("B: storage under artifact-private, authenticated read, anonymous 403")
        client = await asyncio.to_thread(self.storage_client, SERVICE_CRED)
        prefix = f"{self.args.project}/{self.name}/"
        for rel, raw in files.items():
            body = client.get_object(Bucket=BUCKET, Key=prefix + rel)["Body"].read()
            self.check(f"B {rel}: authenticated GET equals the source sha256 ({sha(raw)[:12]})", sha(body) == sha(raw))
            url = f"{PUBLIC}/{BUCKET}/{urllib.parse.quote(prefix + rel)}"
            self.check(f"B {rel}: anonymous GET is 403", anonymous(url) == 403)
        listed = sorted(o["Key"] for o in client.list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", []))
        self.check("B: the prefix holds exactly the files", listed == sorted(prefix + p for p in files))
        self.check("B: anonymous bucket list is 403", anonymous(f"{PUBLIC}/{BUCKET}/?list-type=2") == 403)
        self.check("B: anonymous PUT is 403",
                   anonymous(f"{PUBLIC}/{BUCKET}/{prefix}anon.txt", "PUT", b"x") == 403)
        anon = rootbg.mc(["anonymous", "get", f"{rootbg.ALIAS}/{BUCKET}"], timeout=60, text=True)  # `delo` has no access here
        self.check("B: mc anonymous get says private", "private" in anon.stdout and "download" not in anon.stdout)
        self.check("B: nothing of this artifact under projects or share",
                   all(anonymous(f"{PUBLIC}/{b}/{urllib.parse.quote(prefix + 'index.html')}") == 404
                       for b in ("projects", "share")))

        print("C: no hub")
        hubs_after = await asyncio.to_thread(self.hub_snapshot)
        self.check("C: the projects hub index objects of the slug are unchanged", hubs_before == hubs_after)
        self.check("C: artifact-private holds no index-* object", not any("/index-" in k for k in listed))
        return cid, reply

    async def step_d(self, first_cid: str, first_reply: dict) -> None:
        print("D: republish: same bytes is duplicate, other bytes supersede one location")
        first_key = first_reply["data"]["idempotency_key"]
        first_art = first_reply["data"]["artifact"]["artifact_id"]
        cid, reply = await self.send("D1", self.files(1), datetime.now(timezone.utc))
        if self.check("D1: a terminal reply arrived", reply is not None):
            await asyncio.sleep(2)
            self.check("D1: state duplicate", reply["data"]["state"] == "duplicate")
            self.check("D1: same idempotency key", reply["data"]["idempotency_key"] == first_key)
            self.check("D1: names the first fact", reply["data"].get("event_ids") == [first_key])
            self.check("D1: no second fact", len(self.facts_for(cid)) == 0)
            self.wire_is_url_free("D1", reply, None)
        cid2, reply2 = await self.send("D2", self.files(2), datetime.now(timezone.utc))
        if self.check("D2: a terminal reply arrived", reply2 is not None):
            self.check("D2: state published", reply2["data"]["state"] == "published")
            self.check("D2: same artifact_id (one location)", reply2["data"]["artifact"]["artifact_id"] == first_art)
            self.check("D2: a new idempotency key", reply2["data"]["idempotency_key"] != first_key)
            await self.wait_for(lambda: len(self.facts_for(cid2)) >= 1, self.args.timeout)
            self.wire_is_url_free("D2", reply2, (self.facts_for(cid2) or [None])[0])
            client = await asyncio.to_thread(self.storage_client, SERVICE_CRED)
            prefix = f"{self.args.project}/{self.name}/"
            listed = sorted(o["Key"] for o in client.list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", []))
            self.check("D2: the stale object was pruned, only index.html remains", listed == [prefix + "index.html"])

    def project_dir(self) -> Path | None:
        mapping = json.loads(Path(self.args.mapping).read_text())
        target = mapping.get(self.args.project)
        return Path(self.args.vault_root) / target if target else None

    async def step_vault(self, files_v1: dict[str, bytes]) -> None:
        print("V: the vault copy and the URL-less pointer note")
        base = self.project_dir()
        if not self.check("V: the project has a vault mapping", base is not None and base.is_dir()):
            return
        found: list[Path] = []

        def look() -> bool:
            found[:] = sorted(base.glob(f"*/{self.name}.md"))
            return bool(found)

        await self.wait_for(look, self.args.timeout)
        if not self.check("V: a pointer note <name>.md appeared next to the artifact folder", len(found) >= 1):
            return
        note = found[0]
        text = note.read_text()
        print(f"  note {note.relative_to(Path(self.args.vault_root))}")
        # the vault editor re-serialises frontmatter within seconds (quotes dropped): accept both forms
        self.check("V: note host is minio-private", re.search(r'^host:\s*"?minio-private"?\s*$', text, re.M) is not None)
        self.check("V: note says the link is not recorded", "Link: not recorded (private host, no link)" in text)
        self.check("V: note carries no URL, locator, bucket name or entry_url", not URLISH.search(text))
        self.check("V: note points at the vault copy", "vault_folder:" in text)
        folder = note.parent / self.name
        self.check("V: the vault folder exists", folder.is_dir())
        # The projector may have projected v1 or (if it raced the supersede) v2 bytes; each file it wrote
        # must equal one of the two published versions.
        known = {sha(raw) for v in (1, 2) for raw in self.files(v).values()}
        written = [p for p in folder.rglob("*") if p.is_file()] if folder.is_dir() else []
        self.check("V: at least index.html landed in the vault", any(p.name.startswith("index") for p in written))
        self.check("V: every vault file equals a published version's sha256", all(sha(p.read_bytes()) in known for p in written))

    def scope_step(self) -> None:
        print("S: credentials and policies")
        svc = self.storage_client(SERVICE_CRED)
        key = f"scope-probe/{uuid.uuid4().hex[:16]}/probe.txt"
        body = f"scope probe {self.nonce}".encode()
        svc.put_object(Bucket=BUCKET, Key=key, Body=body, ContentType="text/plain")
        self.check("S service: put to artifact-private is allowed", True)
        self.check("S service: list in artifact-private is allowed",
                   [o["Key"] for o in svc.list_objects_v2(Bucket=BUCKET, Prefix=key).get("Contents", [])] == [key])
        self.check("S service: authenticated get is allowed", svc.get_object(Bucket=BUCKET, Key=key)["Body"].read() == body)
        self.check("S service: the probe is not anonymously readable", anonymous(f"{PUBLIC}/{BUCKET}/{key}") == 403)

        proj = self.storage_client(PROJECTOR_CRED)
        self.check("S projector: get from artifact-private is allowed", proj.get_object(Bucket=BUCKET, Key=key)["Body"].read() == body)
        self.check("S projector: list in artifact-private is allowed",
                   [o["Key"] for o in proj.list_objects_v2(Bucket=BUCKET, Prefix=key).get("Contents", [])] == [key])
        try:
            proj.get_object(Bucket=BUCKET, Key=key + ".missing")
        except Exception as exc:  # botocore ClientError
            self.check("S projector: a missing key is NoSuchKey (permanent), not AccessDenied", error_code(exc) == "NoSuchKey")
        else:
            self.check("S projector: a missing key is NoSuchKey (permanent), not AccessDenied", False)

        def denied(label: str, fn) -> None:
            try:
                fn()
            except Exception as exc:  # botocore ClientError
                self.check(label, error_code(exc) in {"AccessDenied", "403"})
            else:
                self.check(label, False)

        denied("S projector: put to artifact-private is denied",
               lambda: proj.put_object(Bucket=BUCKET, Key=f"scope-probe/{uuid.uuid4().hex}", Body=b"x"))
        denied("S projector: delete in artifact-private is denied", lambda: proj.delete_object(Bucket=BUCKET, Key=key))
        for bucket in ("projects", "share", "artifact-staging"):
            denied(f"S projector: list of {bucket} is denied", lambda b=bucket: proj.list_objects_v2(Bucket=b, MaxKeys=1))
            denied(f"S projector: put to {bucket} is denied",
                   lambda b=bucket: proj.put_object(Bucket=b, Key=f"scope-probe/{uuid.uuid4().hex}", Body=b"x"))
        svc.delete_object(Bucket=BUCKET, Key=key)
        self.check("S service: delete in artifact-private is allowed",
                   not svc.list_objects_v2(Bucket=BUCKET, Prefix=key).get("Contents"))

        for user, expected in (("artifact-service", SERVICE_POLICIES), ("artifact-vault-projector", PROJECTOR_POLICIES)):
            attached = sorted((mc_json("admin", "user", "info", rootbg.ALIAS, user).get("policyName") or "").split(","))
            print(f"  {user} policies: {attached}")
            self.check(f"S: {user} has exactly its committed policies", attached == sorted(expected))
        for name in ("artifact-service-private-rw", "artifact-vault-projector-private-ro"):
            live = mc_json("admin", "policy", "info", rootbg.ALIAS, name).get("policyInfo", {}).get("Policy")
            filed = json.loads((POLICY_DIR / f"{name}.json").read_text())
            self.check(f"S: policy {name} equals the committed file (action order aside)", canon(live) == canon(filed))
        raw = subprocess.run(["mc", "anonymous", "get-json", f"delo/{BUCKET}"], capture_output=True, text=True, timeout=60).stdout
        self.check("S: artifact-private has no anonymous policy at all", json.loads(raw or "{}") == {})

    async def leak_step(self) -> None:
        print("L: no secret on any surface")
        await asyncio.sleep(3)
        wire = json.dumps(self.replies) + json.dumps(self.facts)
        journal = ""
        for unit in UNITS:
            journal += (await asyncio.to_thread(
                subprocess.run, ["journalctl", "--user", "-u", unit, "--no-pager", "--since",
                                 f"@{int(self.started) - 2}"], capture_output=True, text=True, timeout=120)).stdout
        self.check("L: the unit journals since the start have lines", len(journal.strip().splitlines()) > 1)
        for i, secret in enumerate(self.secrets):
            tag = f"secret#{i}"
            self.check(f"L {tag}: not on the wire", secret not in wire)
            self.check(f"L {tag}: not in either unit journal", secret not in journal)
            rows = await asyncio.to_thread(
                psql, "select count(*) from events e where e.\"time\" >= to_timestamp("
                      f"{int(self.started) - 60}) and row_to_json(e)::text like '%{secret}%'")
            self.check(f"L {tag}: not in any Candystore row", rows == "0")

    # ------------------------------------------------------------------ run

    async def main(self) -> int:
        print(f"private proof tag={self.args.tag} project={self.args.project}")
        LEDGER.private(self.name, project=self.args.project)
        for unit in UNITS if not self.args.no_vault else UNITS[:1]:
            active = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)
            if active.stdout.strip() != "active":
                print(f"FAIL unit {unit} is not active: start it first (see the unit header)")
                return 1
        nc = await nats.connect(self.args.nats_url, name="artifact-service-private-proof", connect_timeout=5)
        try:
            async def on_reply(msg) -> None:
                self.replies.append(json.loads(msg.data))

            async def on_fact(msg) -> None:
                self.facts.append(json.loads(msg.data))

            await nc.subscribe(REPLY_SUBJECT, cb=on_reply)
            await nc.subscribe(FACT_SUBJECT, cb=on_fact)
            await nc.flush()
            cid, reply = await self.step_a_b_c()
            if reply is not None:
                if not self.args.no_vault:
                    await self.step_vault(self.files(1))
                await self.step_d(cid, reply)
            if self.args.no_scope:
                print("S: skipped (--no-scope)")
            else:
                await asyncio.to_thread(self.scope_step)
            await self.leak_step()
        finally:
            await nc.close()
        LEDGER.sweep()
        self.check("cleanup: the private probe is deleted through the service and retired from the vault", LEDGER.all_clean())
        failed = [label for label, ok in self.checks if not ok]
        print(f"\n{len(self.checks) - len(failed)}/{len(self.checks)} checks ok")
        for label in failed:
            print(f"FAILED: {label}")
        return 0 if not failed else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tag", default=datetime.now().strftime("private-%Y%m%d%H%M%S"),
                    help="prefix of the artifact name this run publishes")
    ap.add_argument("--project", default="bloodbank")
    ap.add_argument("--nats-url", default="nats://127.0.0.1:4222")
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--no-scope", action="store_true", help="skip the credential and policy checks (steps S, L secrets)")
    ap.add_argument("--no-vault", action="store_true", help="skip the vault check (the projector unit is not running)")
    ap.add_argument("--vault-root", default=os.environ.get("ARTIFACT_VAULT_ROOT", str(Path.home() / "code" / "DeLoDocs")))
    ap.add_argument("--mapping", default=os.environ.get(
        "ARTIFACT_VAULT_MAPPING", str(Path.home() / ".config" / "bloodbank" / "artifact-vault-mapping.json")))
    args = ap.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", args.tag):
        ap.error("--tag must be lowercase letters, digits and hyphens")
    return asyncio.run(Proof(args).main())


if __name__ == "__main__":
    raise SystemExit(main())
