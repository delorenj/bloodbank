#!/usr/bin/env python3
"""Live proof for story 5.5: artifact storage is writable through artifact-service only.

  python3 ops/live/artifact-lock-proof.py [--tag T] [--timeout 120] [--skip-service-writes]
  python3 ops/live/artifact-lock-proof.py --ssh mac      # the machine steps, on another machine

Machine steps (V P L O), run here or, with --ssh HOST, on HOST (its skillex checkout is pulled with
`git pull --ff-only` and must be at this machine's all-skills HEAD; the remote interpreter is /usr/bin/python3
and `mc` is found under /opt/homebrew/bin):

  V  `publish.py --version` lists both LOCK_CONTRACTS, `path service; alias artifacts`
  P  a real publish of a directory holding a >600 KiB file (so a claim-check ref is staged) answers published,
     the URL and the big file answer 200 with the source sha256. It runs with the RETIRED switches set to their
     old "off" values (ARTIFACTS_VIA_SERVICE=0, ARTIFACTS_BUS=0, ARTIFACTS_LEGACY_MC_ALIAS=delo) and still goes
     through the command: they are ignored
  L  locked: every MinIO alias on the machine (every alias at s3.delo.sh or :9012, `delo`, `delodrive`,
     `artifacts`, `ship-board`, ...) is refused (AccessDenied) when it puts into `projects`, `share` and
     `artifact-private`, and when it removes the object P published; the object is still served afterwards.
     `deloroot` is absent. No alias in `config.json` or `config.json.old` carries `delorenj` or one of its
     service-account keys. Then the test artifact is removed with `publish.py --delete`, and its URL answers 404
  O  others: `delo` makes a throwaway bucket `lock-probe-<tag>`, puts, gets and removes in it and removes the
     bucket; `ls` of `recordings`, `holocene-auto`, `earshot`, `daily-reports` and `builds` succeeds

Local-only steps (they need the vault):

  R  the shared R2 keys (item "Cloudflare R2 - video bucket (v.delo.sh)") are refused on a list of `video`
  T  both shared Cloudflare tokens of the before-state (the R2 writer e245dca1 and the cache purge token
     81fc35db) read back `status: disabled` (read-only GET /user/tokens/<id> with the account's global key)
  G  the live `agent-general` policy equals the committed file (action order aside), and that file denies
     bucket-config and delete rights on `artifact-staging` (so a `delo` command cannot make staging public,
     drop its ILM rule or delete a staged blob: AD-8 "ILM is the only reaper")
  A  the `agent-pad-upload` container (its S3 credential comes from op refs, not a root env file) lists
     `holocene-auto`, and a put into `projects` from inside it is refused
  W  the service writes with its OWN tokens: `artifact-service-r2-publish-proof.py` run under the unit's env.op
     publishes to R2 `video`, purges the edge and removes what it wrote (skip with --skip-service-writes)

Root is never read into a config: the one break-glass use (the service-account list) builds an ephemeral
`MC_HOST_*` alias in the child environment. Prints ids, states, codes and key NAMES only (an access key at most
6 characters): never a secret, token value or body. Evidence goes to ops/live/evidence/artifact-service-5-5/.
Exit 1 when any check fails. Stdlib only; `op` for R, A and the break-glass list.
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
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
ALL_SKILLS = Path.home() / "code" / "skillex" / "all-skills"
EVIDENCE = REPO / "ops" / "live" / "evidence" / "artifact-service-5-5"
BEFORE = REPO / "_bmad-output" / "implementation-artifacts" / "spec-5-5-before"
ENV_OP = REPO / "ops" / "systemd" / "artifact-service" / "artifact-service.env.op"
R2_PROOF = REPO / "ops" / "live" / "artifact-service-r2-publish-proof.py"
MISE_PYTHON = Path.home() / ".local/share/mise/installs/python/3.14.4/bin/python3.14"

CONTRACTS = ("bloodbank.project.artifact.create.v1", "bloodbank.project.artifact.delete.v1")
VERSION_RE = re.compile(r"^publish\.py contract ((?:\S+ )*\S+); path service; alias (\S+)$")
DENIED_RE = re.compile(r"access\s*denied|accessdenied|insufficient permissions", re.I)
LOCK_BUCKETS = ("projects", "share", "artifact-private")
OTHER_BUCKETS = ("recordings", "holocene-auto", "earshot", "daily-reports", "builds")
ROOT_NAMES = {"delorenj", "minioadmin"}
ROOT_ITEM = "hwatizsoschtnq5oleume6kdpu"      # "DeLoDrive (MinIO)": break-glass only
SHARED_ITEM = "yd5qvshbstx2kfn2gualwm2jwa"    # "Cloudflare R2 - video bucket (v.delo.sh)": disabled in 5.5
RETIRED_ENV = {"ARTIFACTS_VIA_SERVICE": "0", "ARTIFACTS_BUS": "0", "ARTIFACTS_LEGACY_MC_ALIAS": "delo"}

CHECKS: list = []
TRANSCRIPT: list = []

# Makes the test tree where the publisher runs and prints only its digests. >600 KiB so it is claim-checked.
TREE_PY = r"""
import hashlib, json, os, sys, tempfile
tag = sys.argv[1]
d = tempfile.mkdtemp(prefix="lock-proof-")
page = ("<!doctype html><meta charset=utf-8><title>lock proof %s</title>"
        "<h1>artifact lock proof %s</h1><a href=data.txt>data</a>\n" % (tag, tag)).encode()
blob = (("lock-proof-%s-" % tag) + "0123456789abcdef" * 64 + "\n").encode() * 700
open(os.path.join(d, "index.html"), "wb").write(page)
open(os.path.join(d, "data.txt"), "wb").write(blob)
print(json.dumps({"dir": d, "index_sha": hashlib.sha256(page).hexdigest(),
                  "data_sha": hashlib.sha256(blob).hexdigest(), "data_bytes": len(blob)}))
"""

# Lists a machine's mc aliases from the config files (names, urls, 6 characters of the key) and says which key
# is root or a root service account, given the key names on stdin. The secret key is never read out.
CONFIG_PY = r"""
import json, os, sys
root = set(json.load(sys.stdin))


def is_root(key):
    # a full key or name, or a key that starts with a stored 6-character prefix
    return bool(key) and (key in root or any(len(r) >= 6 and key.startswith(r) for r in root))


out = []
for name in ("config.json", "config.json.old"):
    path = os.path.expanduser("~/.mc/" + name)
    if not os.path.exists(path):
        continue
    for alias, row in sorted(json.load(open(path)).get("aliases", {}).items()):
        key = row.get("accessKey") or ""
        out.append({"file": name, "alias": alias, "url": row.get("url"), "key6": key[:6],
                    "root": is_root(key)})
print(json.dumps(out))
"""


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""), flush=True)
    return bool(ok)


def say(line: str) -> None:
    TRANSCRIPT.append(line)
    print(f"      {line}", flush=True)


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


def op_read(ref: str) -> str:
    r = subprocess.run(["op", "read", ref], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def root_env() -> dict | None:
    """Break-glass: an ephemeral MC_HOST_rootbg in a CHILD environment only (never a config file, never argv)."""
    user = op_read(f"op://DeLoSecrets/{ROOT_ITEM}/username")
    password = op_read(f"op://DeLoSecrets/{ROOT_ITEM}/password")
    if not user or not password:
        return None
    env = dict(os.environ)
    env["MC_HOST_rootbg"] = f"https://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(password, safe='')}@s3.delo.sh"
    return env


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

    def publish(self, args: list, timeout: int, env: dict | None = None) -> subprocess.CompletedProcess:
        quoted = " ".join(shlex.quote(a) for a in args)
        prefix = "env " + " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted((env or {}).items())) + " " if env else ""
        return self.sh(f"{prefix}{shlex.quote(self.python)} {shlex.quote(self.scripts + '/publish.py')} {quoted}",
                       timeout=timeout)

    def aliases(self) -> list:
        """[{alias, URL, accessKey}] of every mc alias (the secret key is dropped here)."""
        r = self.mc("alias list --json")
        rows = []
        for line in r.stdout.decode().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("status") == "success" and row.get("alias"):
                rows.append({"alias": row["alias"], "URL": row.get("URL") or "", "accessKey": row.get("accessKey") or ""})
        return rows


def local_head() -> str:
    return subprocess.run(["git", "-C", str(ALL_SKILLS), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()


def prepare_remote(m: Machine, result: dict) -> bool:
    """Resolve and fast-forward HOST's skillex checkout; the proof then runs its scripts."""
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
    return check(f"remote all-skills HEAD equals local HEAD ({m.ssh})", head == mine, f"remote {head[:12]} local {mine[:12]}")


def root_keys() -> set:
    """Names and access keys of root and its service accounts: the before-state file plus the live list (break-glass)."""
    keys = set(ROOT_NAMES)
    path = BEFORE / "delorenj-svcaccts.jsonl"
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                row = json.loads(line)
                keys.update((row.get("accessKey"), row.get("key_prefix")))
            except ValueError:
                pass
    env = root_env()
    if env:
        live = subprocess.run(["mc", "admin", "user", "svcacct", "list", "rootbg", "delorenj", "--json"],
                              capture_output=True, text=True, env=env)
        for line in live.stdout.splitlines():
            try:
                keys.add(json.loads(line).get("accessKey"))
            except ValueError:
                pass
    keys.discard(None)
    keys.discard("")
    return keys


def is_root_key(key: str, keys: set) -> bool:
    """Same match as CONFIG_PY: a full key or name, or a key that starts with a stored 6-character prefix."""
    return bool(key) and (key in keys or any(len(k) >= 6 and key.startswith(k) for k in keys))


def step_version(m: Machine, label: str) -> None:
    r = m.publish(["--version"], 60)
    line = r.stdout.decode().strip()
    match = VERSION_RE.match(line)
    contracts = match.group(1).split() if match else []
    check(f"V {label}: --version holds both LOCK_CONTRACTS, path service, alias artifacts",
          r.returncode == 0 and bool(match) and all(c in contracts for c in CONTRACTS) and match.group(2) == "artifacts",
          line or r.stderr.decode().strip()[:160])


def step_publish(m: Machine, label: str, tag: str, day: str, timeout: int) -> dict:
    name = f"lock-proof-{tag}"
    tree = m.sh(f"{shlex.quote(m.python)} - {shlex.quote(tag)}", stdin=TREE_PY.encode())
    try:
        info = json.loads(tree.stdout.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        check(f"P {label}: the test tree was made", False, tree.stderr.decode().strip()[:160])
        return {"name": name, "published": False}
    check(f"P {label}: the test tree holds a >600 KiB file", info["data_bytes"] > 600 * 1024, f"{info['data_bytes']} bytes")
    r = m.publish([info["dir"], "--project", "bloodbank", "--name", name, "--date", day], timeout, env=RETIRED_ENV)
    receipt, url = parse_receipt(r.stdout.decode())
    published = r.returncode == 0 and receipt.get("ok") is True and receipt.get("state") == "published"
    check(f"P {label}: a staged publish through the command is published, the retired env switches ignored",
          published and bool(receipt.get("command_id")),
          f"exit={r.returncode} state={receipt.get('state')} stderr={r.stderr.decode().strip()[:160]}")
    status, got = anonymous(url)
    check(f"P {label}: the URL answers 200 with the source sha256", status == 200 and sha(got) == info["index_sha"],
          f"http {status}")
    status, got = anonymous(url.rsplit("/", 1)[0] + "/data.txt")
    check(f"P {label}: the large file answers 200 with the source sha256", status == 200 and sha(got) == info["data_sha"],
          f"http {status} {len(got)} bytes")
    m.sh(f"rm -rf {shlex.quote(info['dir'])}")
    return {"name": name, "published": published, "state": receipt.get("state"), "url": url, "day": day,
            "command_id": receipt.get("command_id"), "data_bytes": info["data_bytes"], "index_sha": info["index_sha"]}


def minio_aliases(rows: list) -> list:
    return [r for r in rows if "s3.delo.sh" in r["URL"] or r["URL"].rstrip("/").endswith(":9012")]


def step_locked(m: Machine, label: str, tag: str, published: dict, keys: set, result: dict) -> dict:
    out: dict = {"aliases": {}}
    rows = m.aliases()
    names = {r["alias"] for r in rows}
    check(f"L {label}: `deloroot` is not an alias", "deloroot" not in names, f"{len(rows)} aliases")
    targets = minio_aliases(rows)
    check(f"L {label}: the machine has `delo` and `artifacts` MinIO aliases", {"delo", "artifacts"} <= {t["alias"] for t in targets},
          ", ".join(sorted(t["alias"] for t in targets)))
    object_key = f"projects/bloodbank/{published.get('day')}/{published.get('name')}/index.html"
    for t in targets:
        alias, per = t["alias"], {}
        out["aliases"][alias] = per
        for bucket in LOCK_BUCKETS:
            r = m.mc(f"pipe {shlex.quote(alias)}/{bucket}/lock-proof-{tag}.txt", stdin=b"denied\n", timeout=60)
            per[f"put {bucket}"] = denial(r)
            check(f"L {label}: `{alias}` put into {bucket} is refused", per[f"put {bucket}"] == "AccessDenied", per[f"put {bucket}"])
            say(f"{label} alias={alias} key={t['accessKey'][:6] or '-'} put {bucket}: {per[f'put {bucket}']}")
        if published.get("published"):
            r = m.mc(f"rm {shlex.quote(alias)}/{object_key}", timeout=60)
            per["rm projects object"] = denial(r)
            check(f"L {label}: `{alias}` rm of the published projects object is refused",
                  per["rm projects object"] == "AccessDenied", per["rm projects object"])
            say(f"{label} alias={alias} rm {object_key.rsplit('/', 1)[0]}/...: {per['rm projects object']}")
    if published.get("published"):
        status, got = anonymous(published["url"])
        check(f"L {label}: the object is still served after every refused rm",
              status == 200 and sha(got) == published["index_sha"], f"http {status}")
    # no root in either config file
    r = m.sh(f"{shlex.quote(m.python)} -c {shlex.quote(CONFIG_PY)}", stdin=json.dumps(sorted(keys)).encode())
    try:
        configs = json.loads(r.stdout.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        configs = []
    check(f"L {label}: config.json and config.json.old were read", {c["file"] for c in configs} == {"config.json", "config.json.old"},
          f"{len(configs)} alias rows")
    roots = [f"{c['file']}:{c['alias']}" for c in configs if c["root"] or c["key6"] == "delore"]
    check(f"L {label}: no alias in config.json or config.json.old carries `delorenj` or one of its service accounts",
          not roots, ", ".join(roots) or f"{len(keys)} root keys checked")
    out["config_aliases"] = [{k: c[k] for k in ("file", "alias", "url", "key6")} for c in configs]
    # clean-up through the service
    if published.get("published"):
        r = m.publish(["--delete", published["name"], "--project", "bloodbank", "--date", published["day"]], 120)
        try:
            receipt = json.loads(r.stdout.decode())
        except ValueError:
            receipt = {}
        check(f"L {label}: publish.py --delete answers deleted", r.returncode == 0 and receipt.get("state") == "deleted",
              f"exit={r.returncode} state={receipt.get('state')} objects={receipt.get('objects_deleted')}")
        status = 0
        for _ in range(5):
            status, _body = anonymous(published["url"])
            if status == 404:
                break
            time.sleep(2)
        check(f"L {label}: the URL answers 404 afterwards", status == 404, f"http {status}")
    return out


def step_others(m: Machine, label: str, tag: str) -> dict:
    out: dict = {}
    bucket = f"lock-probe-{tag}".lower()
    body = f"lock probe {tag}\n".encode()
    mb = m.mc(f"mb delo/{bucket}")
    ok = check(f"O {label}: `delo` makes a throwaway bucket", mb.returncode == 0, f"exit {mb.returncode}")
    try:
        if ok:
            put = m.mc(f"pipe delo/{bucket}/probe.txt", stdin=body)
            check(f"O {label}: put into it", put.returncode == 0, f"exit {put.returncode}")
            got = m.mc(f"cat delo/{bucket}/probe.txt")
            check(f"O {label}: get from it returns the same bytes", got.returncode == 0 and got.stdout == body, f"exit {got.returncode}")
            rm = m.mc(f"rm delo/{bucket}/probe.txt")
            check(f"O {label}: remove from it", rm.returncode == 0, f"exit {rm.returncode}")
    finally:
        rb = m.mc(f"rb --force delo/{bucket}")
        ls = m.mc("ls --json delo/")
        names = [json.loads(line).get("key", "") for line in ls.stdout.decode().splitlines() if line.startswith("{")]
        check(f"O {label}: the throwaway bucket is removed", rb.returncode == 0 and f"{bucket}/" not in names, f"exit {rb.returncode}")
    for other in OTHER_BUCKETS:
        r = m.mc(f"ls --json delo/{other}/", timeout=60)
        out[other] = r.returncode == 0
        check(f"O {label}: `delo` lists {other}", r.returncode == 0, f"exit {r.returncode}")
    return out


def step_shared_r2() -> dict:
    """R. The shared item's S3 keys, in an ephemeral alias of a child environment, must be refused."""
    ak = op_read(f"op://DeLoSecrets/{SHARED_ITEM}/access_key_id")
    sk = op_read(f"op://DeLoSecrets/{SHARED_ITEM}/secret_access_key")
    endpoint = op_read(f"op://DeLoSecrets/{SHARED_ITEM}/endpoint")
    if not (ak and sk and endpoint):
        check("R the shared item's keys resolve from the vault", False)
        return {}
    scheme, _, host = endpoint.partition("://")
    env = dict(os.environ)
    env["MC_HOST_sharedr2"] = f"{scheme}://{urllib.parse.quote(ak, safe='')}:{urllib.parse.quote(sk, safe='')}@{host}"
    r = subprocess.run(["mc", "ls", "--json", "sharedr2/video/"], capture_output=True, text=True, env=env, timeout=60)
    text = (r.stdout + r.stderr).lower()
    refused = r.returncode != 0 and ("access denied" in text or "unauthorized" in text or "401" in text or "403" in text
                                     or "invalid" in text or "signature" in text or "forbidden" in text)
    check("R the shared item's R2 keys are refused on a list of `video`", refused, f"token id {ak[:8]} exit {r.returncode}")
    say(f"shared R2 key {ak[:8]}: list video -> {'refused' if refused else 'ACCEPTED'}")
    return {"key_id": ak[:8], "refused": refused}


def cf_get(path: str, email: str, key: str) -> dict:
    request = urllib.request.Request(f"https://api.cloudflare.com/client/v4{path}",
                                     headers={"X-Auth-Email": email, "X-Auth-Key": key, "User-Agent": "artifact-proof/1"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except (urllib.error.URLError, OSError, ValueError):
        return {}


def step_shared_tokens() -> dict:
    """T. Both shared Cloudflare tokens (R2 writer, cache purge) are disabled, read back, not trusted from the record."""
    ids = [t["id"] for t in json.loads((BEFORE / "cloudflare-shared-tokens.json").read_text())]
    email = op_read("op://DeLoSecrets/Cloudflare/username")
    gkey = op_read("op://DeLoSecrets/Cloudflare/globalAPIToken")
    out: dict = {}
    check("T the Cloudflare account credential resolves from the vault", bool(email and gkey))
    for token_id in ids:
        status = (cf_get(f"/user/tokens/{token_id}", email, gkey).get("result") or {}).get("status") if email and gkey else None
        check(f"T shared Cloudflare token {token_id[:8]} reads back disabled", status == "disabled", f"status {status}")
        out[token_id[:8]] = status
    gkey = ""
    check("T the before-state names exactly two shared tokens", len(ids) == 2, f"{len(ids)} ids")
    return out


# Statements the committed agent-general policy must carry for artifact-staging (bucket and objects).
STAGING_DENIED = ("s3:Delete*", "s3:PutBucket*", "s3:PutLifecycleConfiguration")


def _canon_policy(policy: dict) -> list:
    out = []
    for st in policy.get("Statement", []):
        norm = {k: (sorted(v) if isinstance(v, list) else v) for k, v in st.items() if k != "Sid"}
        out.append(json.dumps(norm, sort_keys=True))
    return sorted(out)


def step_agent_general_policy() -> dict:
    """G. The live policy is the committed file, and the file keeps staging's config and blobs out of `delo`'s reach."""
    import rootbg  # noqa: PLC0415  break-glass root for `mc admin policy info`
    path = Path.home() / "docker" / "stacks" / "persistence" / "minio" / "policies" / "agent-general-no-artifact-write.json"
    filed = json.loads(path.read_text())
    denies = [st for st in filed.get("Statement", []) if st.get("Effect") == "Deny"
              and {"arn:aws:s3:::artifact-staging", "arn:aws:s3:::artifact-staging/*"} <= set(st.get("Resource", []))]
    actions = {a for st in denies for a in st.get("Action", [])}
    check("G the committed agent-general policy denies delete and bucket config on artifact-staging",
          set(STAGING_DENIED) <= actions, f"{sorted(actions)}")
    check("G ... and never denies PutObject there (agents may stage with `delo` too)",
          "s3:PutObject" not in actions and "s3:Put*" not in actions and "s3:*" not in actions)
    r = rootbg.mc(["admin", "policy", "info", rootbg.ALIAS, "agent-general-no-artifact-write", "--json"], timeout=60, text=True)
    try:
        live = json.loads(r.stdout).get("policyInfo", {}).get("Policy") or {}
    except ValueError:
        live = {}
    check("G the live agent-general policy equals the committed file (action order aside)",
          bool(live) and _canon_policy(live) == _canon_policy(filed), f"exit {r.returncode}")
    return {"staging_denied": sorted(actions)}


def step_agent_pad() -> dict:
    """A. The agent-pad upload proxy holds the agent-general credential, not root."""
    out: dict = {}
    ls = subprocess.run(["docker", "exec", "agent-pad-upload", "/usr/local/bin/mc", "ls", "delo/holocene-auto/"],
                        capture_output=True, text=True, timeout=60)
    check("A agent-pad-upload lists holocene-auto", ls.returncode == 0 and "inbox/" in ls.stdout, f"exit {ls.returncode}")
    put = subprocess.run(["docker", "exec", "-i", "agent-pad-upload", "/usr/local/bin/mc", "pipe", "delo/projects/lock-proof.txt"],
                         input="denied\n", capture_output=True, text=True, timeout=60)
    code = denial(subprocess.CompletedProcess([], put.returncode, put.stdout.encode(), put.stderr.encode()))
    check("A agent-pad-upload put into projects is refused", code == "AccessDenied", code)
    who = subprocess.run(["docker", "exec", "agent-pad-upload", "/usr/local/bin/mc", "alias", "list", "delo", "--json"],
                         capture_output=True, text=True, timeout=60)
    try:
        key = json.loads(who.stdout.splitlines()[0]).get("accessKey", "")
    except (ValueError, IndexError):
        key = ""
    check("A agent-pad-upload's alias is not root", bool(key) and not is_root_key(key, root_keys()), f"key {key[:6]}")
    out.update(list_ok=ls.returncode == 0, put_projects=code, key6=key[:6])
    say(f"agent-pad-upload alias delo key={key[:6]} ls holocene-auto: exit {ls.returncode}; put projects: {code}")
    compose = Path.home() / "docker" / "stacks" / "websites" / "agent-pad"
    check("A agent-pad has no plaintext s3.env and an s3.env.op of op refs",
          not (compose / "s3.env").exists() and (compose / "s3.env.op").exists()
          and all(line.split("=", 1)[1].startswith("op://") for line in (compose / "s3.env.op").read_text().splitlines()
                  if "=" in line and not line.startswith("#")))
    return out


def step_service_writes(timeout: int) -> dict:
    """W. The service's own R2 writer and purge tokens publish, purge and clean up."""
    py = str(MISE_PYTHON) if MISE_PYTHON.exists() else sys.executable
    r = subprocess.run(["op", "run", f"--env-file={ENV_OP}", "--", py, str(R2_PROOF)],
                       capture_output=True, text=True, timeout=max(timeout, 600), cwd=str(REPO))
    lines = (r.stdout or "").strip().splitlines()
    tail = [line for line in lines if re.search(r"\b(ok|FAIL|checks?|passed|failed)\b", line, re.I)][-6:]
    check("W artifact-service-r2-publish-proof.py passes under the unit's env.op", r.returncode == 0,
          f"exit {r.returncode}: {(lines[-1] if lines else r.stderr.strip()[-160:])[:160]}")
    for line in tail:
        say("r2-publish-proof: " + re.sub(r"[A-Za-z0-9_-]{40,}", "<redacted>", line)[:200])
    return {"exit": r.returncode, "tail": tail}


def machine_steps(m: Machine, label: str, tag: str, timeout: int, result: dict) -> None:
    day = datetime.now().strftime("%Y-%m-%d")
    LEDGER.page(f"lock-proof-{tag}", date=day)
    section: dict = {}
    result[label] = section
    keys = root_keys()
    step_version(m, label)
    published = step_publish(m, label, tag, day, timeout)
    section["publish"] = {k: v for k, v in published.items() if k not in ("url", "index_sha")}
    section["locked"] = step_locked(m, label, tag, published, keys, result)
    section["others"] = step_others(m, label, tag)


def finish(result: dict, rc: int) -> int:
    result["cleanup"] = LEDGER.sweep()
    failed = [c for c in CHECKS if not c[1]]
    result["checks"] = [{"name": n, "ok": ok, "detail": d} for n, ok, d in CHECKS]
    result["transcript"] = TRANSCRIPT
    result["ok"] = not failed and rc == 0
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    out = EVIDENCE / f"lock-proof-{result['host']}-{result['tag']}.json"
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} checks ok; evidence {out.relative_to(REPO)}")
    return 0 if result["ok"] else 1


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tag", default=datetime.now().strftime("%Y%m%d-%H%M%S"))
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--ssh", metavar="HOST", help="run the machine steps (V P L O) on HOST")
    ap.add_argument("--skip-service-writes", action="store_true", help="skip W (the service's own R2 publish proof)")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.tag):
        ap.error("--tag may contain only letters, digits, dot, underscore and dash")
    result: dict = {"tag": args.tag, "host": args.ssh or "local"}
    print(f"artifact lock proof {args.tag} on {args.ssh or 'this machine'}")
    m = Machine(args.ssh)
    if args.ssh and not prepare_remote(m, result):
        return finish(result, 1)
    machine_steps(m, args.ssh or "local", args.tag, args.timeout, result)
    if not args.ssh:
        result["shared_r2"] = step_shared_r2()
        result["shared_tokens"] = step_shared_tokens()
        result["agent_general_policy"] = step_agent_general_policy()
        result["agent_pad"] = step_agent_pad()
        if not args.skip_service_writes:
            result["service_writes"] = step_service_writes(args.timeout)
    return finish(result, 0)


if __name__ == "__main__":
    sys.exit(main())
