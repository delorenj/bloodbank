#!/usr/bin/env python3
"""Live share proof for artifact-service (story 2.3). Reusable by 2.4, 2.5 and any later change to the
share path: `publish.py --share` through the one door, with the token proven absent from every surface
that must not hold it.

Run it with the unit running the story 2.3 code (real MinIO, NATS, Candystore). It drives the real
client scripts (an isolated client spool) and only observes:

  ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-share-proof.py \\
      [--unit bloodbank-artifact-service] [--tag share-<stamp>] [--timeout 90] [--no-scope]

Steps (a core NATS subscription to the reply and fact subjects is open for the whole run):

  A  a share folder  -> `--share`: `published`, receipt `share: true`, share_token, URL last on stdout;
                        reply and fact carry share_token_sha256 and no entry_url; every file's anonymous
                        GET of share/<token>/<name>/<path> equals the source sha256
  B  same token      -> `--share-token T` rerun: `duplicate`, same idempotency key, same URL
  C  new token       -> `--share` again, same bytes: `published`, new artifact_id and key; share A still 200
  D  internal link   -> a page with an internal host: `rejected` / `internal_link`, exit 1, URL 404, the
                        `.rejected/` record holds `<share-token>`; the same page with `--allow-link` is
                        `published`
  E  leak sweep      -> the token is in NO reply, NO fact, NO Candystore row, NO byte of the service's
                        sqlite file (+WAL/SHM), NO line of the unit journal since the run started, and no
                        file of the client spool; the hash is in the reply and the fact
  S  credential      -> the artifact-service credential can put, list and delete in `share`, cannot put to
                        `artifact-staging`; the attached policies equal the committed files; `share` stays
                        anonymous GetObject-only (a bucket list and a PUT are refused, the policy JSON is
                        unchanged). Needs boto3, mc (alias delo) and `op`; skipped with --no-scope.

It prints ids, states, digests and counts only: never a token (tokens are shown as `<token:ab12..>`), a
body or a credential. Exit 1 when any check fails. Needs nats-py (the mise python has it), docker
(Candystore psql), systemctl/journalctl --user.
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rootbg  # noqa: E402  break-glass root for `mc admin` (story 5.5: `delo` is agent-general)

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
SKILL_SCRIPTS = Path.home() / "code" / "skillex" / "all-skills" / "artifacts" / "scripts"
POLICY_DIR = Path.home() / "docker" / "stacks" / "persistence" / "minio" / "policies"
EVIDENCE = REPO / "ops" / "live" / "evidence" / "artifact-service-2-3"
REPLY_SUBJECT = "bloodbank.rpy.project.artifact.create"
FACT_SUBJECT = "bloodbank.evt.project.artifact.published"
PUBLIC = "https://s3.delo.sh"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TOKEN_RE = re.compile(r"[0-9a-f]{24}")
SERVICE_STATE = Path.home() / ".local/state/artifact-service"
CRED_REFS = {"ARTIFACT_SERVICE_S3_ACCESS_KEY": "op://DeLoSecrets/pu2opum6bnvhqln5d3ucgjjbva/username",
             "ARTIFACT_SERVICE_S3_SECRET_KEY": "op://DeLoSecrets/pu2opum6bnvhqln5d3ucgjjbva/credential"}
POLICIES = ("artifact-service-private-rw", "artifact-service-projects-rw", "artifact-service-share-rw",
            "artifact-service-staging-ro")  # the service user's four committed policies (private-rw since story 5.1)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def short(token: str) -> str:
    return f"<token:{token[:4]}..>"


def anonymous(url: str, method: str = "GET", data: bytes | None = None) -> tuple[int, bytes]:
    """A request with no credentials of any kind."""
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"}, method=method, data=data)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (urllib.error.URLError, OSError):
        return 0, b""


def psql(sql: str) -> str:
    """SQL goes over stdin, so a token never shows in a process listing."""
    out = subprocess.run(
        ["docker", "exec", "-i", "candystore-postgres", "psql", "-U", "candystore", "-d", "candystore",
         "-At", "-F", "|", "-f", "-"],
        input=sql, capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError(f"candystore query exited {out.returncode}")
    return out.stdout.strip()


def uuid_arg(value: str) -> str:
    if not UUID_RE.match(value):
        raise ValueError("not a uuid")
    return value


def canon(policy: dict) -> dict:
    """A policy with each statement's Action and Resource as a sorted list (MinIO returns a set in its own order)."""
    def lst(value):
        return sorted([value] if isinstance(value, str) else value)
    return {**policy, "Statement": [{**st, **{k: lst(st[k]) for k in ("Action", "Resource") if k in st}}
                                    for st in policy["Statement"]]}


def op_read(ref: str) -> str:
    out = subprocess.run(["op", "read", ref], capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError("op read failed")
    return out.stdout.strip()


class Proof:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.checks: list[tuple[str, bool]] = []
        self.replies: list[dict] = []
        self.facts: list[dict] = []
        self.spool = Path(tempfile.mkdtemp(prefix="share-proof-spool-"))
        self.work = Path(tempfile.mkdtemp(prefix="share-proof-work-"))
        self.env = {**os.environ, "ARTIFACTS_COMMAND_SPOOL": str(self.spool)}
        self.nonce = uuid.uuid4().hex
        self.tokens: list[str] = []
        self.started = time.time()

    # ------------------------------------------------------------------ plumbing

    def check(self, label: str, ok: bool) -> bool:
        self.checks.append((label, bool(ok)))
        print(f"{'ok  ' if ok else 'FAIL'} {label}")
        return bool(ok)

    def scrub(self, text: str) -> str:
        for token in self.tokens:
            text = text.replace(token, short(token))
        return text

    def count(self, rows: list[dict], command_id: str) -> int:
        return sum(1 for r in rows if r.get("causationid") == command_id)

    async def wait_for(self, predicate, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.5)
        return predicate()

    async def publish(self, path: Path, name: str, *extra: str) -> tuple[int, dict, str, str]:
        """(exit code, receipt, last stdout line, stderr). Receipt is {} when there is none."""
        cmd = [self.args.client_python, str(SKILL_SCRIPTS / "publish.py"), str(path), "--name", name,
               "--project", self.args.project, *extra]
        proc = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=120,
                                       env=self.env)
        lines = proc.stdout.rstrip("\n").split("\n")
        receipt: dict = {}
        if proc.returncode == 0 and len(lines) > 1:
            try:
                receipt = json.loads("\n".join(lines[:-1]))
            except ValueError:
                receipt = {}
        token = receipt.get("share_token")
        if token and token not in self.tokens:
            self.tokens.append(token)
        if token:
            LEDGER.share(name, token, project=self.args.project)
        return proc.returncode, receipt, lines[-1] if lines else "", proc.stderr

    def show(self, receipt: dict) -> None:
        keep = ("state", "share", "command_id", "idempotency_key", "event_ids", "verified", "files", "entry_url")
        print("  receipt " + self.scrub(json.dumps({k: receipt[k] for k in keep if k in receipt}, sort_keys=True)))

    def share_url(self, token: str, name: str, rel: str) -> str:
        return f"{PUBLIC}/share/{token}/{name}/" + "/".join(urllib.parse.quote(p) for p in rel.split("/"))

    def check_bytes(self, label: str, token: str, name: str, files: dict[str, bytes]) -> None:
        for rel, raw in files.items():
            status, body = anonymous(self.share_url(token, name, rel))
            print(f"  GET share/{short(token)}/{name}/{rel} status={status} sha256={sha(body)}")
            self.check(f"{label} {rel}: anonymous GET 200", status == 200)
            self.check(f"{label} {rel}: sha256 equals local ({sha(raw)[:12]})", sha(body) == sha(raw))

    def reply_for(self, cid: str) -> dict | None:
        return next((r for r in self.replies if r.get("causationid") == cid), None)

    # ------------------------------------------------------------------ steps

    async def publish_step(self, label: str, path: Path, name: str, files: dict[str, bytes],
                           *extra: str, expect: str = "published", token: str | None = None) -> dict | None:
        print(f"{label}: {name} {' '.join(self.scrub(x) for x in extra)}")
        code, receipt, last, err = await self.publish(path, name, *extra)
        self.show(receipt)
        self.check(f"{label}: exit 0", code == 0)
        if code != 0 or not receipt:
            print(f"  stderr: {self.scrub(err.strip()[:300])}")
            return None
        cid = uuid_arg(receipt["command_id"])
        tok = receipt["share_token"]
        self.check(f"{label}: state {expect}", receipt.get("state") == expect and receipt.get("ok") is True)
        self.check(f"{label}: receipt is a share receipt", receipt.get("share") is True and bool(TOKEN_RE.fullmatch(tok)))
        self.check(f"{label}: token is the one given" if token else f"{label}: token minted by the client",
                   token is None or tok == token)
        self.check(f"{label}: URL is the share URL, last on stdout",
                   last == receipt.get("entry_url") and last.startswith(f"{PUBLIC}/share/{tok}/{name}/"))
        await self.wait_for(lambda: self.reply_for(cid) is not None, self.args.timeout)
        if expect == "published":
            await self.wait_for(lambda: self.count(self.facts, cid) >= 1, self.args.timeout)
        await asyncio.sleep(2)  # a (wrong) second reply or fact would arrive by now
        replies = [r for r in self.replies if r.get("causationid") == cid]
        self.check(f"{label}: exactly 1 reply for the command_id", len(replies) == 1)
        if replies:
            artifact = replies[0]["data"].get("artifact") or {}
            self.check(f"{label}: reply carries share_token_sha256", artifact.get("share_token_sha256") == sha(tok.encode()))
            self.check(f"{label}: reply has no entry_url", "entry_url" not in artifact)
            self.check(f"{label}: reply host minio-share", artifact.get("host") == "minio-share")
        facts = self.count(self.facts, cid)
        self.check(f"{label}: {'exactly 1' if expect == 'published' else 'no'} fact for the command_id",
                   facts == (1 if expect == "published" else 0))
        self.check_bytes(label, tok, name, files)
        return receipt

    async def internal_step(self) -> None:
        print("D: a page with an internal link")
        name = f"{self.args.tag}-link"
        token = uuid.uuid4().hex[:24]
        self.tokens.append(token)
        page = self.work / f"{name}.html"
        body = (f"<!doctype html><meta charset=utf-8><title>link</title>"
                f"<a href='https://grafana.delo.sh/d/abc'>graph</a><p>D {self.nonce}</p>\n").encode()
        page.write_bytes(body)
        code, receipt, last, err = await self.publish(page, name, "--share-token", token)
        print(f"  exit={code} stderr={self.scrub(err.strip()[:420])}")
        self.check("D: exit 1, nothing on stdout", code == 1 and last == "")
        try:
            failure = json.loads(err.strip().splitlines()[0])
        except (ValueError, IndexError):
            failure = {}
        self.check("D: rejected / internal_link", failure.get("state") == "rejected" and failure.get("error_code") == "internal_link")
        self.check("D: message names the path and the hit", "grafana.delo.sh" in failure.get("error", ""))
        self.check("D: stderr shows no token", token not in err)
        status, _ = anonymous(self.share_url(token, name, f"{name}.html"))
        index = anonymous(self.share_url(token, name, "index.html"))[0]
        self.check("D: nothing was written (the share URL is 404)", status == 404 and index == 404)
        records = list((self.spool / ".rejected").glob("*.json"))
        self.check("D: a .rejected record exists and holds <share-token>, never the token",
                   len(records) == 1 and token not in records[0].read_text() and "<share-token>" in records[0].read_text())
        cid = failure.get("command_id", "")
        reply = self.reply_for(cid) if UUID_RE.match(cid) else None
        self.check("D: the rejected reply carries no token", reply is not None and token not in json.dumps(reply))
        self.check("D: no fact", UUID_RE.match(cid) is not None and self.count(self.facts, cid) == 0)
        # the same page, same token, with the link allowed
        await self.publish_step("D2", page, name, {"index.html": body}, "--share-token", token,
                                "--allow-link", "grafana.delo.sh", token=token)

    async def leak_sweep(self) -> None:
        print("E: the token is on no surface that must not hold it")
        await asyncio.sleep(3)
        wire = json.dumps(self.replies) + json.dumps(self.facts)
        spool_text = b"".join(p.read_bytes() for p in self.spool.rglob("*") if p.is_file())
        db_bytes = b"".join(p.read_bytes() for p in SERVICE_STATE.glob("state.sqlite3*") if p.is_file())
        journal = (await asyncio.to_thread(
            subprocess.run, ["journalctl", "--user", "-u", self.args.unit, "--no-pager", "--since",
                             f"@{int(self.started) - 2}"], capture_output=True, text=True, timeout=120)).stdout
        self.check("E: the unit journal since the start has lines", len(journal.strip().splitlines()) > 1)
        wal = SERVICE_STATE / "state.sqlite3-wal"
        print(f"  sweep: replies={len(self.replies)} facts={len(self.facts)} sqlite={len(db_bytes)}B "
              f"(wal={wal.stat().st_size if wal.exists() else 0}B) journal={len(journal)}B tokens={len(self.tokens)}")
        for token in self.tokens:
            tag = short(token)
            sha_hex = sha(token.encode())
            self.check(f"E {tag}: not in any captured reply or fact", token not in wire)
            self.check(f"E {tag}: not in any byte of the service sqlite file (+WAL/SHM)", token.encode() not in db_bytes)
            self.check(f"E {tag}: not in the unit journal", token not in journal)
            self.check(f"E {tag}: not in any client spool file (entries are resolved; .rejected is redacted)",
                       token.encode() not in spool_text)
            rows = await asyncio.to_thread(
                psql, "select count(*) from events e where e.\"time\" >= to_timestamp("
                      f"{int(self.started) - 60}) and row_to_json(e)::text like '%{token}%'")
            self.check(f"E {tag}: not in any Candystore row", rows == "0")
            self.check(f"E {tag}: its sha256 is in a reply and a fact", sha_hex in wire)
            fact = await asyncio.to_thread(
                psql, "select count(*) from events e where e.\"time\" >= to_timestamp("
                      f"{int(self.started) - 60}) and row_to_json(e)::text like '%{sha_hex}%'")
            self.check(f"E {tag}: its sha256 is in a Candystore fact row", fact != "0")

    def credential_env(self) -> dict | None:
        env = {k: os.environ.get(k, "") for k in CRED_REFS}
        if all(env.values()):
            return env
        try:
            return {k: op_read(ref) for k, ref in CRED_REFS.items()}
        except (RuntimeError, OSError):
            return None

    def mc_json(self, *args: str) -> dict:
        out = rootbg.mc([*args, "--json"], timeout=60, text=True)  # admin calls: break-glass root, not `delo`
        return json.loads(out.stdout.splitlines()[0]) if out.stdout.strip() else {}

    def scope_step(self) -> None:
        print("S: the artifact-service credential and the share bucket")
        creds = self.credential_env()
        if creds is None:
            self.check("S: the service credential is readable (op read or env)", False)
            return
        sys.path.insert(0, str(REPO / "services" / "artifact-service"))
        from artifact_service.adapters.s3_store import make_client

        client = make_client(creds)
        key = f"{uuid.uuid4().hex[:24]}/scope-probe/probe.txt"
        body = f"scope probe {self.nonce}".encode()
        client.put_object(Bucket="share", Key=key, Body=body, ContentType="text/plain")
        self.check("S: put to share is allowed", True)
        listed = [o["Key"] for o in client.list_objects_v2(Bucket="share", Prefix=key.split("/")[0]).get("Contents", [])]
        self.check("S: list in share is allowed", listed == [key])
        status, got = anonymous(f"{PUBLIC}/share/{key}")
        self.check("S: the probe is anonymously readable (GetObject)", status == 200 and got == body)
        client.delete_object(Bucket="share", Key=key)
        self.check("S: delete in share is allowed", anonymous(f"{PUBLIC}/share/{key}")[0] == 404)
        try:
            client.put_object(Bucket="artifact-staging", Key=f"scope-probe/{uuid.uuid4().hex}", Body=b"x")
        except Exception as exc:  # botocore ClientError
            code = ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", type(exc).__name__)
            self.check("S: put to artifact-staging stays denied", code in {"AccessDenied", "403"})
        else:
            self.check("S: put to artifact-staging stays denied", False)
        info = self.mc_json("admin", "user", "info", rootbg.ALIAS, "artifact-service")
        attached = sorted((info.get("policyName") or "").split(","))
        print(f"  attached policies: {attached}")
        self.check("S: exactly the four committed policies are attached", attached == sorted(POLICIES))
        for name in POLICIES:
            live = self.mc_json("admin", "policy", "info", rootbg.ALIAS, name).get("policyInfo", {}).get("Policy")
            filed = json.loads((POLICY_DIR / f"{name}.json").read_text())
            self.check(f"S: policy {name} equals the committed file (action order aside)",
                       canon(live) == canon(filed))
        raw = subprocess.run(["mc", "anonymous", "get-json", "delo/share"], capture_output=True, text=True, timeout=60).stdout
        live_anon = json.loads(raw)
        before = json.loads((EVIDENCE / "before" / "anonymous-share.json").read_text())
        self.check("S: the anonymous policy on share is unchanged (GetObject only)", live_anon == before)
        self.check("S: anonymous bucket list is refused", anonymous(f"{PUBLIC}/share/?list-type=2")[0] in {403, 404})
        self.check("S: anonymous PUT is refused",
                   anonymous(f"{PUBLIC}/share/{uuid.uuid4().hex[:24]}/x.txt", "PUT", b"x")[0] in {401, 403})

    # ------------------------------------------------------------------ run

    async def main(self) -> int:
        print(f"share proof tag={self.args.tag} unit={self.args.unit} project={self.args.project}")
        active = subprocess.run(["systemctl", "--user", "is-active", self.args.unit], capture_output=True, text=True)
        if active.stdout.strip() != "active":
            print(f"FAIL unit {self.args.unit} is not active: start it first (see the unit header)")
            return 1
        nc = await nats.connect(self.args.nats_url, name="artifact-service-share-proof", connect_timeout=5)
        try:
            async def on_reply(msg) -> None:
                self.replies.append(json.loads(msg.data))

            async def on_fact(msg) -> None:
                self.facts.append(json.loads(msg.data))

            await nc.subscribe(REPLY_SUBJECT, cb=on_reply)
            await nc.subscribe(FACT_SUBJECT, cb=on_fact)
            await nc.flush()

            folder = self.work / "folder"
            (folder / "assets").mkdir(parents=True)
            files = {
                "index.html": (f"<!doctype html><meta charset=utf-8><title>Share proof</title>"
                               f"<link rel=stylesheet href=assets/style.css><p>naïve — 日本語 {self.nonce}</p>\n").encode(),
                "assets/style.css": b"body{font-family:sans-serif}\n",
                "assets/logo.png": b"\x89PNG\r\n\x1a\n" + os.urandom(2048),
            }
            for rel, raw in files.items():
                (folder / rel).write_bytes(raw)
            name = f"{self.args.tag}-folder"

            first = await self.publish_step("A", folder, name, files, "--share")
            if first:
                token = first["share_token"]
                again = await self.publish_step("B", folder, name, files, "--share-token", token,
                                                expect="duplicate", token=token)
                if again:
                    self.check("B: same idempotency key", again["idempotency_key"] == first["idempotency_key"])
                    self.check("B: same URL", again["entry_url"] == first["entry_url"])
                    self.check("B: a new command_id", again["command_id"] != first["command_id"])
                second = await self.publish_step("C", folder, name, files, "--share")
                if second:
                    ra, rb = self.reply_for(first["command_id"]), self.reply_for(second["command_id"])
                    self.check("C: a new token", second["share_token"] != token)
                    self.check("C: a new idempotency key", second["idempotency_key"] != first["idempotency_key"])
                    self.check("C: a new artifact_id", bool(ra and rb) and
                               ra["data"]["artifact"]["artifact_id"] != rb["data"]["artifact"]["artifact_id"])
                    self.check_bytes("C: share A is untouched", token, name, files)
            await self.internal_step()
            await self.leak_sweep()
            if self.args.no_scope:
                print("S: skipped (--no-scope)")
            else:
                await asyncio.to_thread(self.scope_step)
        finally:
            await nc.close()
            shutil.rmtree(self.spool, ignore_errors=True)
            shutil.rmtree(self.work, ignore_errors=True)
        LEDGER.sweep()
        self.check("cleanup: every share probe is deleted through the service and retired from the vault", LEDGER.all_clean())
        failed = [label for label, ok in self.checks if not ok]
        print(f"\n{len(self.checks) - len(failed)}/{len(self.checks)} checks ok")
        for label in failed:
            print(f"FAILED: {label}")
        return 0 if not failed else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--unit", default="bloodbank-artifact-service")
    ap.add_argument("--tag", default=datetime.now().strftime("share-%Y%m%d%H%M%S"),
                    help="prefix of the artifact names this run publishes")
    ap.add_argument("--project", default="bloodbank")
    ap.add_argument("--no-scope", action="store_true", help="skip the credential and policy checks (step S)")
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
