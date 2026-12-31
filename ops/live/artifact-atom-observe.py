#!/usr/bin/env python3
"""Observe the live artifact service for the atom contracts `artifact.write` and `artifact.identity`.

  python3 ops/live/artifact-atom-observe.py write|identity

It publishes small pages through the real client, then looks at what happened without asking the service: an
anonymous GET for the bytes, Candystore for the facts, `mc` for a write that must be refused. It prints one JSON
observation and gives no verdict; contracts/atoms/*.toml holds the expectations and ops/live/atom-probe.py judges.
Everything it publishes is removed again (bucket, hubs and vault copy). Exit 1 only when it could not observe.
Needs docker (Candystore psql), mc and the artifacts skill. Stdlib only.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import uuid
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import REPO, SCRIPTS, ProbeLedger  # noqa: E402

LEDGER = ProbeLedger(keep=False, at_exit=True)  # also when a step stops halfway
PROJECT = "bloodbank"
BASE = "https://s3.delo.sh/projects"
FACT_WAIT_S = 60
SETTLE_S = 5  # long enough for a fact that should not exist to arrive
WRITE_ALIASES = ("artifacts", "delo")  # the aliases every agent machine carries
DENIED_RE = re.compile(r"access\s*denied|insufficient permissions", re.I)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def get(url: str) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (urllib.error.URLError, OSError):
        return 0, b""


def facts(kind: str, command_id: str | None, wait: float = FACT_WAIT_S) -> list[dict]:
    """The recorded facts one command caused; waits for the first, then lets a wrong second one arrive."""
    if not command_id:
        return []
    sql = ("select coalesce(json_agg(json_build_object('id', id, 'producer', producer, 'service', service, "
           "'causationid', causationid, 'data', data)), '[]') from events "
           f"where causationid = '{uuid.UUID(command_id)}' and type = 'bloodbank.project.artifact.{kind}'")

    def query() -> list[dict]:
        proc = subprocess.run(["docker", "exec", "candystore-postgres", "psql", "-U", "candystore", "-d", "candystore",
                               "-At", "-c", sql], capture_output=True, text=True, timeout=60)
        if proc.returncode:
            raise RuntimeError(f"the Candystore query exited {proc.returncode}")
        return json.loads(proc.stdout)

    deadline = time.monotonic() + wait
    while not query() and time.monotonic() < deadline:
        time.sleep(1)
    time.sleep(SETTLE_S)
    return query()


def publish(name: str, files: dict[str, bytes]) -> dict:
    with tempfile.TemporaryDirectory(prefix="atom-probe-") as folder:
        for rel, raw in files.items():
            (Path(folder) / rel).write_bytes(raw)
        proc = subprocess.run([sys.executable, str(SCRIPTS / "publish.py"), folder, "--name", name, "--project", PROJECT],
                              capture_output=True, text=True, timeout=180)
    body, _, last = proc.stdout.rstrip("\n").rpartition("\n")
    try:
        doc = json.loads(body)
    except ValueError:
        doc = {}
    keep = ("ok", "state", "command_id", "idempotency_key", "event_ids", "entry_url")
    return {"exit": proc.returncode, "last_line": last, **{k: doc.get(k) for k in keep},
            **({} if proc.returncode == 0 else {"stderr": proc.stderr.strip()[-300:]})}


def direct_write(alias: str, place: str) -> dict:
    """Try to put an object into the bucket without the service. It must be refused and must not be served."""
    target = f"{alias}/projects/{place}/direct-{alias}.txt"
    proc = subprocess.run(["mc", "pipe", target], input=b"must be refused\n", capture_output=True, timeout=60)
    denied = DENIED_RE.search((proc.stdout + proc.stderr).decode(errors="replace"))
    result = "written" if proc.returncode == 0 else "AccessDenied" if denied else f"other (exit {proc.returncode})"
    status = get(f"{BASE}/{place}/direct-{alias}.txt")[0]
    if result == "written":
        subprocess.run(["mc", "rm", target], capture_output=True, timeout=60)
    return {"alias": alias, "result": result, "served_status": status}


def pages(tag: str) -> dict[str, bytes]:
    return {"index.html": f"<!doctype html><meta charset=utf-8><title>{tag}</title><p>{tag}\n".encode(),
            "data.txt": f"{tag} data\n".encode()}


def sweep() -> dict:
    with contextlib.redirect_stdout(sys.stderr):  # stdout is the observation
        receipts = LEDGER.sweep()
    return {"clean": LEDGER.all_clean(), "receipts": receipts}


def observe_write(tag: str, today: str) -> dict:
    files, place = pages(tag), f"{PROJECT}/{today}/{tag}"
    urls = {rel: f"{BASE}/{place}/{rel}" for rel in files}
    seen: dict = {"before": {"statuses": [get(u)[0] for u in urls.values()]}}
    LEDGER.page(tag, project=PROJECT, date=today)
    seen["publish"] = publish(tag, files)
    seen["served"] = []
    for rel, url in urls.items():
        status, body = get(url)
        seen["served"].append({"path": rel, "status": status, "sha256": sha(body), "sent_sha256": sha(files[rel])})
    seen["published_facts"] = facts("published", seen["publish"]["command_id"])
    seen["direct_writes"] = [direct_write(alias, place) for alias in WRITE_ALIASES]
    seen["cleanup"] = sweep()
    seen["delete"] = seen["cleanup"]["receipts"][0]
    seen["after"] = {"statuses": [get(u)[0] for u in urls.values()]}
    seen["deleted_facts"] = facts("deleted", seen["delete"].get("command_id"))
    return seen


def recompute(namespace: uuid.UUID, today: str, name: str, served: dict[str, bytes]) -> dict:
    """Both ids from the contract's formula, over the bytes the public address serves. Shares no code with the service."""
    location = f"minio-projects|{PROJECT}|{today}|{name}"
    manifest = sha("".join(sorted(f"{rel} {sha(raw)}\n" for rel, raw in served.items())).encode())
    return {"artifact_id": str(uuid.uuid5(namespace, location)), "manifest_sha256": manifest,
            "event_id": str(uuid.uuid5(namespace, f"{location}|{manifest}"))}


def observe_identity(tag: str, today: str) -> dict:
    contract = tomllib.loads((REPO / "contracts/atoms/artifact.identity.v1.toml").read_text(encoding="utf-8"))
    namespace = uuid.UUID(contract["atom"]["formula"]["namespace"])
    one, two, other = pages(tag), pages(f"{tag} edited"), f"{tag}-elsewhere"
    seen: dict = {}
    for step, name, files, wait in (("first", tag, one, FACT_WAIT_S), ("again", tag, one, 0),
                                    ("edited", tag, two, FACT_WAIT_S), ("elsewhere", other, one, FACT_WAIT_S)):
        LEDGER.page(name, project=PROJECT, date=today)
        receipt = publish(name, files)
        served = {rel: get(f"{BASE}/{PROJECT}/{today}/{name}/{rel}")[1] for rel in files}
        seen[step] = {"receipt": receipt, "facts": facts("published", receipt["command_id"], wait),
                      "recomputed": recompute(namespace, today, name, served)}
    seen["cleanup"] = sweep()
    return seen


def main(argv: list[str]) -> int:
    steps = {"write": observe_write, "identity": observe_identity}
    if len(argv) != 1 or argv[0] not in steps:
        print(__doc__, file=sys.stderr)
        return 2
    seen = steps[argv[0]](f"atom-probe-{argv[0]}-{uuid.uuid4().hex[:10]}", date.today().isoformat())
    print(json.dumps(seen, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
