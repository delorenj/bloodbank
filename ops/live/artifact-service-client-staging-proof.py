#!/usr/bin/env python3
"""Live claim-check proof for the client side of artifact-service (story 2.2). Reusable by 2.4, 2.5 and
epic 3 (video and galleries stage through the same bus.py client).

Default mode drives the real client: it builds a folder over 5 MiB in a temp dir (index.html, a few
random binaries, one small data file; the bytes are new every run), runs
``publish.py`` against it with a temp ``ARTIFACTS_COMMAND_SPOOL`` and expects

  * exit 0, receipt ``state: published`` with ``staged >= 1`` and the entry URL as the last stdout line,
  * every file's anonymous https sha256 equal to the source file's,
  * a command spool with no entry and no blob copies left afterwards,
  * a rerun of the same bytes (new spool) answered ``duplicate``.

``--stage-only-mib N`` instead stages one random N-MiB blob through the client's own staging step
(``bus.copy_blobs`` + ``bus.stage_entry``, nothing is sent to the bus) and reads the object back with
``mc stat``: the size must equal. It is the check to run on a machine that has ``mc`` and the staging
alias but no service (the Mac). Staged blobs are never deleted here; the bucket's ILM reaps them.

The service must run real storage with the story 2.1 code (the loop-clone drop-in in
ops/systemd/artifact-service/bloodbank-artifact-service.service, or the shared checkout after the merge).
Prints ids, states, sizes and digests only: never a body, a token or a credential. Stdlib only:

  ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-client-staging-proof.py
  python3 ops/live/artifact-service-client-staging-proof.py --stage-only-mib 200
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SCRIPTS = Path(os.environ.get("ARTIFACTS_SCRIPTS", Path.home() / "code/skillex/all-skills/artifacts/scripts"))
PUBLISH = SCRIPTS / "publish.py"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
STATS = {"ok": 0, "fail": 0}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check(label: str, ok: bool) -> bool:
    STATS["ok" if ok else "fail"] += 1
    print(f"{'ok  ' if ok else 'FAIL'} {label}")
    return ok


def anonymous_get(url: str) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (urllib.error.URLError, OSError):
        return 0, b""


def run_publish(folder: Path, spool: Path, name: str, timeout: float) -> tuple[int, dict, str, str]:
    env = {**os.environ, "ARTIFACTS_COMMAND_SPOOL": str(spool),
           "ARTIFACTS_BUS_SPOOL": str(spool.parent / "bus-spool")}
    proc = subprocess.run([sys.executable, str(PUBLISH), str(folder), "--name", name, "--project", "bloodbank"],
                          capture_output=True, text=True, env=env, timeout=timeout)
    out = proc.stdout.rstrip("\n")
    url = out.rsplit("\n", 1)[-1] if out else ""
    body = out[:out.rfind("\n")] if "\n" in out else ""
    try:
        receipt = json.loads(body) if body else {}
    except ValueError:
        receipt = {}
    return proc.returncode, receipt, url, proc.stderr


def spool_leftovers(spool: Path) -> list[str]:
    return sorted(str(p.relative_to(spool)) for p in spool.rglob("*") if p.is_file()) if spool.exists() else []


def full_proof(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="client-staging-proof-") as tmp:
        root = Path(tmp)
        folder = root / "site"
        folder.mkdir()
        files = {
            "index.html": f"<!doctype html><title>client staging proof</title><p>nonce {uuid.uuid4().hex}</p>\n".encode(),
            "data.json": json.dumps({"nonce": uuid.uuid4().hex}).encode(),
            "media/a.bin": os.urandom(3 * 1024 * 1024 + 17),
            "media/b.bin": os.urandom(2 * 1024 * 1024 + 5),
            "media/c.bin": os.urandom(700 * 1024),
        }
        for rel, data in files.items():
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_bytes(data)
        total = sum(len(d) for d in files.values())
        name = f"client-staging-{uuid.uuid4().hex[:8]}"
        LEDGER.page(name)
        print(f"folder          {len(files)} files, {total} bytes, name {name}")
        check("the folder is over 5 MiB", total > 5 * 1024 * 1024)

        spool = root / "command-spool"
        code, receipt, url, err = run_publish(folder, spool, name, args.timeout)
        print(f"exit            {code}")
        print(f"state           {receipt.get('state')}  staged={receipt.get('staged')}  command_id={receipt.get('command_id')}")
        if err.strip():
            print(f"stderr          {err.strip().splitlines()[-1][:300]}")
        check("exit 0", code == 0)
        check("receipt state is published", receipt.get("state") == "published")
        check("receipt says staged >= 1", isinstance(receipt.get("staged"), int) and receipt["staged"] >= 1)
        check("the entry URL is the last stdout line", bool(url) and url == receipt.get("entry_url"))
        if receipt.get("state") == "published" and url:
            base = url.rsplit("/", 1)[0]
            for rel, data in sorted(files.items()):
                status, body = anonymous_get(f"{base}/{rel}")
                print(f"  GET {rel} status={status} sha256={sha(body)}")
                check(f"anonymous {rel} sha256 equals the source ({sha(data)[:12]})", status == 200 and sha(body) == sha(data))
        left = spool_leftovers(spool)
        print(f"spool leftovers {left}")
        check("the command spool holds no entry and no blob copies", left == [])

        spool2 = root / "command-spool-2"
        code, receipt2, url2, err2 = run_publish(folder, spool2, name, args.timeout)
        print(f"rerun           exit {code} state {receipt2.get('state')} command_id={receipt2.get('command_id')}")
        check("rerunning the same bytes is a duplicate", code == 0 and receipt2.get("state") == "duplicate")
        check("the rerun leaves the spool empty", spool_leftovers(spool2) == [])
    LEDGER.sweep()
    check("cleanup: the probe is deleted through the service and retired from the vault", LEDGER.all_clean())
    print(f"{STATS['ok']} ok, {STATS['fail']} failed")
    return 0 if STATS["fail"] == 0 else 1


def stage_only(args: argparse.Namespace) -> int:
    sys.path.insert(0, str(SCRIPTS))
    import bus  # noqa: E402  (the client under test)

    with tempfile.TemporaryDirectory(prefix="client-staging-proof-") as tmp:
        root = Path(tmp)
        os.environ["ARTIFACTS_COMMAND_SPOOL"] = str(root / "command-spool")
        blob = root / "blob.bin"
        with open(blob, "wb") as fh:
            for _ in range(args.stage_only_mib):
                fh.write(os.urandom(1024 * 1024))
        size = blob.stat().st_size
        tmp_blobs, [(digest, n)] = bus.copy_blobs([blob])
        command = bus.build_create_command(project="bloodbank", name="client-staging-probe", kind="file",
                                           entry="blob.bin", url_date="2026-12-04", files=[],
                                           staged=[("blob.bin", digest, n, "application/octet-stream")])
        path = bus.command_spool_put(command, "https://s3.delo.sh/projects/bloodbank/2026-12-04/client-staging-probe/blob.bin",
                                     blobs=tmp_blobs)
        entry = bus._read_entry(path)
        print(f"blob            {size} bytes, sha256={digest}")
        stager = bus.Stager()
        try:
            bus.stage_entry(path, entry, stager)
            staged = True
        except bus.StagingError as exc:
            print(f"staging         unavailable: {exc}")
            staged = False
        check("staging step completed", staged)
        if staged:
            proc = subprocess.run(["mc", "stat", "--json", stager.target(digest)], capture_output=True, text=True, timeout=60)
            row = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
            print(f"HEAD            {stager.target(digest)} size={row.get('size')} lastModified={row.get('lastModified')}")
            check("HEAD reads back the same size", proc.returncode == 0 and row.get("size") == size)
            check("a second staging step skips the PUT (fresh)", stager.head(digest, size) == "fresh")
    print(f"{STATS['ok']} ok, {STATS['fail']} failed")
    return 0 if STATS["fail"] == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--stage-only-mib", type=int, default=0,
                    help="stage one random blob of this many MiB through the client and HEAD it (no service needed)")
    ap.add_argument("--timeout", type=float, default=180.0, help="seconds allowed for each publish.py run")
    args = ap.parse_args()
    return stage_only(args) if args.stage_only_mib else full_proof(args)


if __name__ == "__main__":
    raise SystemExit(main())
