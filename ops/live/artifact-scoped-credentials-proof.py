#!/usr/bin/env python3
"""Live proof for story 5.4: every agent machine writes artifacts with a scoped credential.

  python3 ops/live/artifact-scoped-credentials-proof.py [--tag T] [--timeout 120]
  python3 ops/live/artifact-scoped-credentials-proof.py --ssh mac      # the machine steps, on another machine

Machine steps (A V S X C), run here or, with --ssh HOST, on HOST (its skillex checkout is pulled with
`git pull --ff-only` and must be at this machine's all-skills HEAD; the remote interpreter is
/usr/bin/python3 and `mc` is found under /opt/homebrew/bin):

  A  mc alias `artifacts` is the MinIO user `artifact-agent` (not root, not a root service account) and mc alias
     `artifacts-video` is the bucket-`video` read-only R2 token (its key id equals the reader item's)
  V  `publish.py --version` lists both LOCK_CONTRACTS (create and delete), path service, alias artifacts
  S  a real publish of a directory holding a >600 KiB file, so a claim-check ref is staged through
     `artifacts`: exit 0, state published, the URL and the big file answer 200 with the source sha256
  X  `mc` with `artifacts` is refused (AccessDenied) on `projects`, `share` and `artifact-private`;
     `artifacts-video` lists and its write is refused
  C  `publish.py --delete` removes the test artifact and its URL then answers 404

Local-only steps (they need the vault and root):

  R  the root-bypass spike: a throwaway bucket with a Deny-all PutObject bucket policy. A root put succeeds
     (root bypasses a bucket Deny; recorded), the `artifacts` put is refused, the bucket is removed
  B  the ship board's scoped grant (mc alias `ship-board`): a put inside its one prefix is served anonymously,
     a put beside it or into `share` and a delete are refused; the probe is removed with the root alias
  K  the service holds its own credentials: its MinIO user differs from the agent and from root, the unit's
     env file names the service's own R2 writer item (not the shared item, not the reader), the R2 writer
     key id and the purge token's id differ from both shared tokens and from the reader, and Cloudflare
     reports their policies as bucket-video Read+Write and zone Cache Purge

Prints ids, states, codes and key NAMES only: never a secret, token value or body. Evidence goes to
ops/live/evidence/artifact-service-5-4/. Exit 1 when any check fails. Stdlib only; `op` for K.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rootbg  # noqa: E402  break-glass root for `mc admin` (story 5.5: `delo` is agent-general)

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
ALL_SKILLS = Path.home() / "code" / "skillex" / "all-skills"
EVIDENCE = REPO / "ops" / "live" / "evidence" / "artifact-service-5-4"
BEFORE = REPO / "_bmad-output" / "implementation-artifacts" / "spec-5-4-before"
ENV_OP = REPO / "ops" / "systemd" / "artifact-service" / "artifact-service.env.op"

AGENT_USER = "artifact-agent"
CONTRACTS = ("bloodbank.project.artifact.create.v1", "bloodbank.project.artifact.delete.v1")
VERSION_RE = re.compile(r"^publish\.py contract ((?:\S+ )*\S+); path (service|legacy); alias (\S+)$")
# mc words the S3 AccessDenied answer "Insufficient permissions to access this path"
DENIED_RE = re.compile(r"access\s*denied|accessdenied|insufficient permissions", re.I)
ROOT_ALIAS = rootbg.ALIAS  # break-glass root (ephemeral MC_HOST_rootbg, story 5.5); `delo` is agent-general now. Used only by R, B's clean-up, the svcacct list and the root key name in A/K
SHIP_BOARD_ALIAS = "ship-board"  # MinIO user ship-board: s3:PutObject on SHIP_BOARD_PREFIX/* only
SHIP_BOARD_PREFIX = "projects/33god/a88a63b1-830a-5600-9475-23877bff0e0c/g33-ship-board"
PUBLIC_BASE = "https://s3.delo.sh"

SERVICE_S3_ITEM = "pu2opum6bnvhqln5d3ucgjjbva"  # MinIO projects writer (artifact-service)
WRITER_ITEM = "he4o3os42dxug2wms35uz1cwrc"       # Cloudflare R2 - video writer (artifact-service)
READER_ITEM = "3ntydxz0btynchuy8d55vcjovi"       # Cloudflare R2 - video reader (agents)
SHARED_ITEM = "yd5qvshbstx2kfn2gualwm2jwa"       # Cloudflare R2 - video bucket (v.delo.sh): untouched until 5.5
CF_ZONE = "eabc163cde3e31680f10fc313aecdda3"
CF_BUCKET_RESOURCE = "com.cloudflare.edge.r2.bucket.f68a196c5c84014bb85f8ab97b386994_default_video"
PERM_READ = "6a018a9f2fc74eb6b293b0c548f38b39"   # Workers R2 Storage Bucket Item Read
PERM_WRITE = "2efd5506f9c8494dacb1fa10a3e7d5b6"  # Workers R2 Storage Bucket Item Write
PERM_PURGE = "e17beae8b8cb423a99b1730f21238bed"  # Cache Purge

CHECKS: list = []

# Makes the test tree where the publisher runs and prints only its digests. >600 KiB so it is claim-checked.
TREE_PY = r"""
import hashlib, json, os, sys, tempfile
tag = sys.argv[1]
d = tempfile.mkdtemp(prefix="scoped-cred-")
page = ("<!doctype html><meta charset=utf-8><title>scoped credentials %s</title>"
        "<h1>scoped credentials proof %s</h1><a href=data.txt>data</a>\n" % (tag, tag)).encode()
blob = (("scoped-credentials-%s-" % tag) + "0123456789abcdef" * 64 + "\n").encode() * 700
open(os.path.join(d, "index.html"), "wb").write(page)
open(os.path.join(d, "data.txt"), "wb").write(blob)
print(json.dumps({"dir": d, "index_sha": hashlib.sha256(page).hexdigest(),
                  "data_sha": hashlib.sha256(blob).hexdigest(), "data_bytes": len(blob)}))
"""


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""), flush=True)
    return bool(ok)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def anonymous(url: str) -> tuple:
    try:
        request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (urllib.error.URLError, OSError, ValueError):
        return 0, b""


def parse_receipt(out: str) -> tuple:
    lines = out.rstrip("\n").split("\n")
    try:
        return json.loads("\n".join(lines[:-1])), lines[-1]
    except (ValueError, IndexError):
        return {}, lines[-1] if lines else ""


def denial(result: subprocess.CompletedProcess) -> str:
    """The refusal code of a failed mc call: never the output (it can carry URLs)."""
    if result.returncode == 0:
        return "allowed"
    text = (result.stdout + result.stderr).decode(errors="replace")
    return "AccessDenied" if DENIED_RE.search(text) else f"other(exit {result.returncode})"


class Machine:
    """Runs shell commands, mc and publish.py here or over ssh. Secrets are never passed on a command line."""

    def __init__(self, ssh: str | None):
        self.ssh = ssh
        self.python = "/usr/bin/python3" if ssh else sys.executable
        self.scripts = str(ALL_SKILLS / "artifacts" / "scripts")

    def sh(self, cmd: str, stdin: bytes | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
        if self.ssh:
            full = f"export PATH=/opt/homebrew/bin:/usr/local/bin:$PATH; {cmd}"
            argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", self.ssh, full]
        else:
            argv = ["bash", "-c", cmd]
        return subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout)

    def mc(self, args: str, stdin: bytes | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
        return self.sh(f"mc {args}", stdin=stdin, timeout=timeout)

    def publish(self, args: list, timeout: int) -> subprocess.CompletedProcess:
        quoted = " ".join(shlex.quote(a) for a in args)
        return self.sh(f"env -u ARTIFACTS_MC_ALIAS {shlex.quote(self.python)} "
                       f"{shlex.quote(self.scripts + '/publish.py')} {quoted}", timeout=timeout)

    def alias(self, name: str) -> dict:
        """{accessKey, URL} of an mc alias. The secret key is read by mc's JSON and dropped here."""
        r = self.mc(f"alias list {shlex.quote(name)} --json")
        try:
            data = json.loads(r.stdout.decode().splitlines()[0])
        except (ValueError, IndexError):
            return {}
        return {"accessKey": data.get("accessKey"), "URL": data.get("URL")} if data.get("status") == "success" else {}


def local_head() -> str:
    return subprocess.run(["git", "-C", str(ALL_SKILLS), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()


def prepare_remote(m: Machine, result: dict) -> bool:
    """Resolve and fast-forward HOST's skillex checkout; the proof then runs its scripts."""
    host = m.ssh
    r = m.sh("python3 -c \"import os;print(os.path.realpath(os.path.expanduser('~/.agents/skills/artifacts')))\"")
    art = r.stdout.decode().strip()
    if r.returncode != 0 or not art:
        return check("remote checkout resolved", False, r.stderr.decode().strip()[:160])
    top = m.sh(f"git -C {shlex.quote(art)} rev-parse --show-toplevel")
    if top.returncode != 0:
        return check("remote checkout resolved", False, f"{art} is not in a git checkout")
    repo = top.stdout.decode().strip()
    pull = m.sh(f"git -C {shlex.quote(repo)} pull --ff-only", timeout=180)
    check("remote git pull --ff-only", pull.returncode == 0, (pull.stderr or pull.stdout).decode().strip()[-160:])
    head = m.sh(f"git -C {shlex.quote(repo)} rev-parse HEAD").stdout.decode().strip()
    mine = local_head()
    result.update(remote_head=head[:12], local_head=mine[:12])
    m.scripts = f"{art}/scripts"
    return check(f"remote all-skills HEAD equals local HEAD ({host})", head == mine,
                 f"remote {head[:12]} local {mine[:12]}")


def reader_key_id() -> str | None:
    """The reader item's key id (a token id, public by design) from the vault; None where `op` is absent."""
    r = subprocess.run(["op", "read", f"op://DeLoSecrets/{READER_ITEM}/access_key_id"], capture_output=True, text=True)
    return r.stdout.strip() or None if r.returncode == 0 else None


def svcacct_keys() -> set:
    """Access keys of root's service accounts: the before-state file, plus the live list when root is here."""
    keys = set()
    path = BEFORE / "delorenj-svcaccts.jsonl"
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                keys.add(json.loads(line).get("accessKey"))
            except ValueError:
                pass
    live = rootbg.mc(["admin", "user", "svcacct", "list", ROOT_ALIAS, "delorenj", "--json"], text=True)
    for line in live.stdout.splitlines():
        try:
            keys.add(json.loads(line).get("accessKey"))
        except ValueError:
            pass
    keys.discard(None)
    return keys


def step_alias(m: Machine, label: str, reader_id: str | None, keys: set) -> dict:
    agent, video = m.alias("artifacts"), m.alias("artifacts-video")
    root_names = {"delorenj", "minioadmin"}
    key = agent.get("accessKey")
    check(f"A {label}: mc alias `artifacts` is MinIO user {AGENT_USER}", key == AGENT_USER, f"key name {key}")
    check(f"A {label}: it is not root and not a root service account",
          bool(key) and key not in root_names and key not in keys, f"{len(keys)} root service accounts known")
    check(f"A {label}: it points at https://s3.delo.sh", agent.get("URL") == "https://s3.delo.sh", str(agent.get("URL")))
    vkey = video.get("accessKey")
    check(f"A {label}: mc alias `artifacts-video` is the reader token",
          bool(vkey) and vkey == reader_id, "key id matches the reader item" if vkey == reader_id else f"got {vkey}")
    check(f"A {label}: it points at the R2 account endpoint", str(video.get("URL", "")).endswith(".r2.cloudflarestorage.com"),
          str(video.get("URL"))[:60])
    return {"artifacts_key": key, "artifacts_url": agent.get("URL"), "video_key_is_reader": vkey == reader_id}


def step_version(m: Machine, label: str) -> None:
    r = m.publish(["--version"], 60)
    line = r.stdout.decode().strip()
    match = VERSION_RE.match(line)
    contracts = match.group(1).split() if match else []
    check(f"V {label}: --version holds both LOCK_CONTRACTS, path service, alias artifacts",
          r.returncode == 0 and bool(match) and all(c in contracts for c in CONTRACTS)
          and match.group(2) == "service" and match.group(3) == "artifacts", line or r.stderr.decode().strip()[:160])


def step_publish(m: Machine, label: str, tag: str, day: str, timeout: int) -> dict:
    """S, and the test artifact's name for C."""
    name = f"scoped-cred-{tag}"
    tree = m.sh(f"{shlex.quote(m.python)} - {shlex.quote(tag)}", stdin=TREE_PY.encode())
    try:
        info = json.loads(tree.stdout.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        check(f"S {label}: the test tree was made", False, tree.stderr.decode().strip()[:160])
        return {"name": name, "published": False}
    check(f"S {label}: the test tree holds a >600 KiB file", info["data_bytes"] > 600 * 1024, f"{info['data_bytes']} bytes")
    r = m.publish([info["dir"], "--project", "bloodbank", "--name", name, "--date", day], timeout)
    receipt, url = parse_receipt(r.stdout.decode())
    published = r.returncode == 0 and receipt.get("ok") is True and receipt.get("state") == "published"
    check(f"S {label}: a staged publish through `artifacts` is published (exit 0, command_id)",
          published and bool(receipt.get("command_id")),
          f"exit={r.returncode} state={receipt.get('state')} stderr={r.stderr.decode().strip()[:160]}")
    status, got = anonymous(url)
    check(f"S {label}: the URL answers 200 with the source sha256", status == 200 and sha(got) == info["index_sha"],
          f"http {status}")
    status, got = anonymous(url.rsplit("/", 1)[0] + "/data.txt")
    check(f"S {label}: the large file answers 200 with the source sha256", status == 200 and sha(got) == info["data_sha"],
          f"http {status} {len(got)} bytes")
    m.sh(f"rm -rf {shlex.quote(info['dir'])}")
    return {"name": name, "published": published, "state": receipt.get("state"), "url": url,
            "command_id": receipt.get("command_id"), "data_bytes": info["data_bytes"]}


def step_denied(m: Machine, label: str, tag: str) -> dict:
    """X. A write is attempted with an empty-ish body; AccessDenied means nothing was written."""
    codes: dict = {}
    for bucket in ("projects", "share", "artifact-private"):
        r = m.mc(f"pipe artifacts/{bucket}/scoped-credentials-proof-{tag}.txt", stdin=b"denied\n", timeout=60)
        codes[bucket] = denial(r)
        check(f"X {label}: `artifacts` put into {bucket} is refused", codes[bucket] == "AccessDenied", codes[bucket])
    ls = m.mc("ls --json artifacts/artifact-staging/", timeout=60)
    check(f"X {label}: `artifacts` can still list artifact-staging", ls.returncode == 0, f"exit {ls.returncode}")
    r = m.mc("ls --json artifacts-video/video/", timeout=60)
    check(f"X {label}: `artifacts-video` lists the video bucket", r.returncode == 0, f"exit {r.returncode}")
    w = m.mc(f"pipe artifacts-video/video/scoped-credentials-proof-{tag}.txt", stdin=b"denied\n", timeout=60)
    codes["video-write"] = denial(w)
    check(f"X {label}: `artifacts-video` write is refused", codes["video-write"] == "AccessDenied", codes["video-write"])
    return codes


def step_cleanup(m: Machine, label: str, published: dict, day: str) -> None:
    """C."""
    if not published.get("published"):
        check(f"C {label}: delete the test artifact", False, "nothing was published")
        return
    r = m.publish(["--delete", published["name"], "--project", "bloodbank", "--date", day], 120)
    try:
        receipt = json.loads(r.stdout.decode())  # a delete prints one JSON object, no URL line
    except ValueError:
        receipt = {}
    check(f"C {label}: publish.py --delete answers deleted", r.returncode == 0 and receipt.get("state") == "deleted",
          f"exit={r.returncode} state={receipt.get('state')} objects={receipt.get('objects_deleted')}")
    status = 0
    for _ in range(5):
        status, _ = anonymous(published["url"])
        if status == 404:
            break
        time.sleep(2)
    check(f"C {label}: the URL answers 404 afterwards", status == 404, f"http {status}")


def step_root_bypass(tag: str) -> dict:
    """R. Does a bucket Deny-all PutObject stop root? A throwaway bucket answers; it is always removed."""
    bucket = f"scoped-cred-spike-{tag}".lower()
    out: dict = {"bucket": bucket}
    local = Machine(None)
    mb = rootbg.mc(f"mb {ROOT_ALIAS}/{bucket}")
    if not check("R spike bucket created with the root alias", mb.returncode == 0, f"exit {mb.returncode}"):
        return out
    try:
        policy = {"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Principal": {"AWS": ["*"]},
                                                          "Action": ["s3:PutObject"],
                                                          "Resource": [f"arn:aws:s3:::{bucket}/*"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deny-put.json"
            path.write_text(json.dumps(policy))
            setp = rootbg.mc(f"anonymous set-json {shlex.quote(str(path))} {ROOT_ALIAS}/{bucket}")
        check("R Deny-all PutObject bucket policy set on the spike bucket", setp.returncode == 0, f"exit {setp.returncode}")
        root_put = rootbg.mc(f"pipe {ROOT_ALIAS}/{bucket}/root.txt", stdin=b"root\n")
        out["root_put"] = denial(root_put)
        check("R root put succeeds despite the Deny (root bypasses a bucket policy)", root_put.returncode == 0,
              f"root put {out['root_put']}")
        agent_put = local.mc(f"pipe artifacts/{bucket}/agent.txt", stdin=b"agent\n")
        out["agent_put"] = denial(agent_put)
        check("R the `artifacts` put is refused", out["agent_put"] == "AccessDenied", out["agent_put"])
    finally:
        rb = rootbg.mc(f"rb --force {ROOT_ALIAS}/{bucket}")
        gone = rootbg.mc(f"ls --json {ROOT_ALIAS}/")
        names = [json.loads(line).get("key", "") for line in gone.stdout.decode().splitlines() if line.startswith("{")]
        check("R the spike bucket is removed", rb.returncode == 0 and f"{bucket}/" not in names, f"exit {rb.returncode}")
    return out


def step_ship_board(tag: str) -> dict:
    """B. The ship board's scoped grant: a put inside its one prefix (the way update-ship-board.sh writes, same
    Cache-Control) is served anonymously; a put next to it, into `share`, and a delete are refused. The probe has
    no delete grant, so the root alias removes it; the live board itself is never written."""
    out: dict = {"alias": SHIP_BOARD_ALIAS}
    local = Machine(None)
    probe = f"{SHIP_BOARD_PREFIX}/scoped-credentials-proof-{tag}.txt"
    body = f"ship-board scoped grant {tag}\n".encode()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "probe.txt"
            path.write_bytes(body)
            put = local.mc(f"cp {shlex.quote(str(path))} {SHIP_BOARD_ALIAS}/{probe} "
                           "--attr Cache-Control=no-cache,no-transform")
        out["put"] = denial(put)
        check("B `ship-board` puts inside the board prefix", put.returncode == 0, out["put"])
        status, got = anonymous(f"{PUBLIC_BASE}/{probe}")
        check("B the probe answers 200 anonymously with its sha256", status == 200 and sha(got) == sha(body),
              f"http {status}")
        for name, target in (("sibling", f"projects/33god/scoped-credentials-proof-{tag}.txt"),
                             ("share", f"share/scoped-credentials-proof-{tag}.txt")):
            r = local.mc(f"pipe {SHIP_BOARD_ALIAS}/{target}", stdin=b"denied\n", timeout=60)
            out[name] = denial(r)
            check(f"B `ship-board` put outside the board prefix ({name}) is refused", out[name] == "AccessDenied",
                  out[name])
        rm = local.mc(f"rm {SHIP_BOARD_ALIAS}/{probe}", timeout=60)
        out["delete"] = denial(rm)
        check("B `ship-board` cannot delete", out["delete"] != "allowed", out["delete"])
        status, _ = anonymous(f"{PUBLIC_BASE}/{SHIP_BOARD_PREFIX}/data.json")
        check("B the live board data.json answers 200", status == 200, f"http {status}")
    finally:
        rootbg.mc(f"rm {ROOT_ALIAS}/{probe}", timeout=60)
        status = 0
        for _ in range(5):
            status, _ = anonymous(f"{PUBLIC_BASE}/{probe}")
            if status == 404:
                break
            time.sleep(2)
        check("B the probe is removed (root alias)", status == 404, f"http {status}")
    return out


def cf_get(path: str, email: str, key: str) -> dict:
    request = urllib.request.Request(f"https://api.cloudflare.com/client/v4{path}",
                                     headers={"X-Auth-Email": email, "X-Auth-Key": key, "User-Agent": "artifact-proof/1"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except (urllib.error.URLError, OSError, ValueError):
        return {}


def op_read(ref: str) -> str:
    r = subprocess.run(["op", "read", ref], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def policy_shape(token: dict) -> list:
    """[(resource keys, permission group ids)] of a Cloudflare token's policies."""
    return [(sorted(p.get("resources", {})), sorted(g["id"] for g in p.get("permission_groups", [])))
            for p in token.get("policies", [])]


def step_service_credentials(reader_id: str | None) -> dict:
    """K."""
    out: dict = {}
    svc_user = op_read(f"op://DeLoSecrets/{SERVICE_S3_ITEM}/username")
    root_key = rootbg.root_user()
    check("K the service MinIO user is not the agent and not root",
          bool(svc_user) and svc_user not in (AGENT_USER, root_key), f"service user {svc_user or '?'}")
    out["service_user"] = svc_user
    refs = re.findall(r"^ARTIFACT_SERVICE_(?:R2_[A-Z_]+|CF_[A-Z_]+)=op://DeLoSecrets/([a-z0-9]+)/", ENV_OP.read_text(), re.M)
    check("K the unit's five R2/Cloudflare refs all name the service's own writer item",
          len(refs) == 5 and set(refs) == {WRITER_ITEM}, f"{len(refs)} refs, items {sorted(set(refs))}")
    check("K no env ref names the shared item or the reader item", SHARED_ITEM not in refs and READER_ITEM not in refs)

    shared = [t["id"] for t in json.loads((BEFORE / "cloudflare-shared-tokens.json").read_text())]
    writer_id = op_read(f"op://DeLoSecrets/{WRITER_ITEM}/access_key_id")
    purge_value = op_read(f"op://DeLoSecrets/{WRITER_ITEM}/purge_token")
    verify = {}
    if purge_value:
        request = urllib.request.Request("https://api.cloudflare.com/client/v4/user/tokens/verify",
                                         headers={"Authorization": f"Bearer {purge_value}", "User-Agent": "artifact-proof/1"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                verify = json.loads(response.read())
        except (urllib.error.URLError, OSError, ValueError):
            verify = {}
    purge_value = ""
    purge_id = (verify.get("result") or {}).get("id")
    check("K the writer R2 key id and the purge token verify as active tokens",
          bool(writer_id) and bool(purge_id) and (verify.get("result") or {}).get("status") == "active",
          f"writer id {writer_id[:8]}.. purge id {str(purge_id)[:8]}..")
    ids = [i for i in (writer_id, purge_id, reader_id, *shared) if i]
    check("K the writer, purge, reader and both shared token ids are all different", len(ids) == len(set(ids)) == 5,
          f"{len(set(ids))} distinct of {len(ids)}")
    out["token_ids"] = {"writer": writer_id, "purge": purge_id, "reader": reader_id, "shared": shared}

    email = op_read("op://DeLoSecrets/Cloudflare/username")
    gkey = op_read("op://DeLoSecrets/Cloudflare/globalAPIToken")
    writer = (cf_get(f"/user/tokens/{writer_id}", email, gkey).get("result") or {}) if writer_id else {}
    purge = (cf_get(f"/user/tokens/{purge_id}", email, gkey).get("result") or {}) if purge_id else {}
    reader = (cf_get(f"/user/tokens/{reader_id}", email, gkey).get("result") or {}) if reader_id else {}
    gkey = ""
    check("K the writer token's policy is bucket video, Item Read + Write, nothing else",
          policy_shape(writer) == [([CF_BUCKET_RESOURCE], sorted([PERM_READ, PERM_WRITE]))], str(writer.get("name")))
    check("K the purge token's policy is zone v.delo.sh, Cache Purge, nothing else",
          policy_shape(purge) == [([f"com.cloudflare.api.account.zone.{CF_ZONE}"], [PERM_PURGE])], str(purge.get("name")))
    check("K the reader token's policy is bucket video, Item Read only",
          policy_shape(reader) == [([CF_BUCKET_RESOURCE], [PERM_READ])], str(reader.get("name")))
    out["policies"] = {"writer": policy_shape(writer), "purge": policy_shape(purge), "reader": policy_shape(reader)}
    return out


def machine_steps(m: Machine, label: str, tag: str, timeout: int, result: dict, reader_id: str | None) -> None:
    day = datetime.now().strftime("%Y-%m-%d")
    LEDGER.page(f"scoped-cred-{tag}", date=day)
    section: dict = {}
    result[label] = section
    section["alias"] = step_alias(m, label, reader_id, svcacct_keys())
    step_version(m, label)
    published = step_publish(m, label, tag, day, timeout)
    section["publish"] = published
    section["denied"] = step_denied(m, label, tag)
    step_cleanup(m, label, published, day)


def finish(result: dict, rc: int) -> int:
    result["cleanup"] = LEDGER.sweep()
    failed = [c for c in CHECKS if not c[1]]
    result["checks"] = [{"name": n, "ok": ok, "detail": d} for n, ok, d in CHECKS]
    result["ok"] = not failed and rc == 0
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    out = EVIDENCE / f"scoped-credentials-proof-{result['host']}-{result['tag']}.json"
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} checks ok; evidence {out.relative_to(REPO)}")
    return 0 if result["ok"] else 1


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tag", default=datetime.now().strftime("%Y%m%d-%H%M%S"))
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--ssh", metavar="HOST", help="run the machine steps on HOST (A V S X C only)")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.tag):
        ap.error("--tag may contain only letters, digits, dot, underscore and dash")
    result: dict = {"tag": args.tag, "host": args.ssh or "local"}
    print(f"scoped credentials proof {args.tag} on {args.ssh or 'this machine'}")
    reader_id = reader_key_id()
    check("the reader item's key id resolves from the vault", bool(reader_id))
    m = Machine(args.ssh)
    if args.ssh and not prepare_remote(m, result):
        return finish(result, 1)
    machine_steps(m, args.ssh or "local", args.tag, args.timeout, result, reader_id)
    if not args.ssh:
        result["root_bypass"] = step_root_bypass(args.tag)
        result["ship_board"] = step_ship_board(args.tag)
        result["service_credentials"] = step_service_credentials(reader_id)
    return finish(result, 0)


if __name__ == "__main__":
    sys.exit(main())
