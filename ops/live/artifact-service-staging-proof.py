#!/usr/bin/env python3
"""Live claim-check proof for artifact-service (story 2.1). Reusable by 2.2, 2.4, 2.5 and epic 3.

Stages a random N-MiB blob at ``artifact-staging/sha256/<hex>`` with ``mc cp`` (the ``delo`` alias:
the service credential cannot write there, and the client cannot stage until story 2.2), emits a
MIXED command (inline ``index.html`` + ref ``blob.bin``) through ``bin/bb-emit``, waits for the
reply whose ``causationid`` equals the command_id and expects ``published``, then GETs both files
anonymously and compares their sha256 to the local bytes.

``--negatives`` adds a command whose ref names a blob that was never staged: expect ``failed``,
``staged_blob_missing``, ``retryable: true`` and nothing published under that name. It then cleans up
after itself: a ``failed`` row is never final (AD-7), and the parity ``command`` leg counts a non-final
row as a miss for ever, so the proof stages the ghost blob and resends the SAME command_id (after the
stream's 120 s dedupe window, as a client resend would) and expects ``published``. That is also the
live proof that a resend after re-staging re-runs. The proof is therefore safe to rerun.

The unit must be running real storage with the story 2.1 code (the loop-clone drop-in documented
in ops/systemd/artifact-service/bloodbank-artifact-service.service, or the shared checkout after
the merge). Prints ids, states and digests only: never a body or a credential. Needs nats-py and
jsonschema (the mise python has both):

  ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-staging-proof.py \\
      [--mib 3] [--negatives] [--alias delo] [--timeout 60]
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

import nats

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
BUCKET = "artifact-staging"
DEDUPE_WINDOW_S = 120  # BLOODBANK_COMMANDS duplicate_window: the same Nats-Msg-Id inside it is dropped
PUBLIC = "https://s3.delo.sh"

# The bus probe already owns emit(), the manifest helper and the reply constants: reuse, not copy.
_spec = importlib.util.spec_from_file_location("artifact_service_command_probe", HERE / "artifact-service-command-probe.py")
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def anonymous_get(url: str) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (urllib.error.URLError, OSError):
        return 0, b""


def stage(alias: str, data: bytes) -> str:
    """Stage ``data`` at ``artifact-staging/sha256/<hex>``; returns the hex digest."""
    digest = sha(data)
    with tempfile.TemporaryDirectory(prefix="staging-proof-") as tmp:
        blob = Path(tmp) / "blob"
        blob.write_bytes(data)
        proc = subprocess.run(
            ["mc", "cp", "--quiet", str(blob), f"{alias}/{BUCKET}/sha256/{digest}"],
            capture_output=True, text=True, timeout=300,
        )
    if proc.returncode != 0:
        raise SystemExit(f"mc cp failed (rc={proc.returncode}): {proc.stderr.strip().splitlines()[-1:]}")
    return digest


def command_data(name: str, nonce: str, blob: bytes, *, blob_ref: bool = True) -> tuple[dict, bytes]:
    page = f"<!doctype html><title>staging proof</title><p>nonce {nonce}</p>\n".encode("utf-8")
    now = datetime.now(timezone.utc)
    files = [
        {
            "path": "blob.bin", "sha256": sha(blob), "bytes": len(blob), "media_type": "application/octet-stream",
            "ref": f"sha256:{sha(blob)}",
        },
        {
            "path": "index.html", "sha256": sha(page), "bytes": len(page), "media_type": "text/html",
            "inline": {"encoding": "utf8", "data": page.decode("utf-8")},
        },
    ]
    data = {
        "schema_version": 1,
        "project": {"slug": "bloodbank", "name": "bloodbank"},
        "artifact": {
            "name": name, "kind": "page", "audience": "internal", "title": "staging proof", "entry": "index.html",
            "url_date": now.astimezone().strftime("%Y-%m-%d"),
            "manifest_sha256": probe.project_artifact_manifest_sha256(files),
            "files": files,
        },
        "options": {"index": False, "allow_link": []},
        "origin": {
            "tool": "publish.py", "machine": "big-chungus",
            "requested_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
        },
    }
    return data, page


async def send_and_wait(nc, data: dict, args: argparse.Namespace, command_id: str | None = None) -> dict | None:
    command_id = command_id or str(uuid.uuid4())
    replies: asyncio.Queue = asyncio.Queue()

    async def on_reply(msg) -> None:
        import json

        doc = json.loads(msg.data)
        if doc.get("causationid") == command_id:
            await replies.put(doc)

    sub = await nc.subscribe(probe.REPLY_SUBJECT, cb=on_reply)
    await nc.flush()
    ids = probe.emit(data, command_id, args.host, args.port)
    print(f"command_id      {ids['command_id']}")
    end = asyncio.get_running_loop().time() + args.timeout
    try:
        while asyncio.get_running_loop().time() < end:
            try:
                candidate = await asyncio.wait_for(replies.get(), timeout=1)
            except asyncio.TimeoutError:
                continue
            if candidate["data"]["state"] in probe.TERMINAL:
                return candidate
    finally:
        await sub.unsubscribe()
    return None


async def run(args: argparse.Namespace) -> int:
    checks: list[tuple[str, bool]] = []

    def check(label: str, ok: bool) -> None:
        checks.append((label, bool(ok)))
        print(f"{'ok  ' if ok else 'FAIL'} {label}")

    nc = await nats.connect(f"nats://{args.host}:{args.port}", name="artifact-service-staging-proof", connect_timeout=5)
    try:
        # ---- happy path: stage, publish a mixed command, compare bytes anonymously
        blob = os.urandom(args.mib * 1024 * 1024)
        digest = stage(args.alias, blob)
        print(f"staged          {BUCKET}/sha256/{digest} ({len(blob)} bytes)")
        name = f"{args.name}-{uuid.uuid4().hex[:8]}"
        LEDGER.page(name)
        data, page = command_data(name, uuid.uuid4().hex, blob)
        reply = await send_and_wait(nc, data, args)
        check("terminal reply arrived", reply is not None)
        if reply is None:
            return 1
        state = reply["data"]["state"]
        print(f"reply state     {state}")
        check("mixed inline + ref command is published", state == "published")
        if state != "published":
            print(f"error           {reply['data'].get('error')}")
        else:
            entry_url = reply["data"]["artifact"]["entry_url"]
            base = entry_url.rsplit("/", 1)[0]
            for rel, raw in (("index.html", page), ("blob.bin", blob)):
                status, body = anonymous_get(f"{base}/{rel}")
                print(f"  GET {rel} status={status} sha256={sha(body)}")
                check(f"anonymous {rel} sha256 equals local ({sha(raw)[:12]})", status == 200 and sha(body) == sha(raw))
            status, _ = anonymous_get(f"{PUBLIC}/{BUCKET}/sha256/{digest}")
            check("staged blob is not anonymously readable (403)", status == 403)

        # ---- negative: a ref to a blob that was never staged
        if args.negatives:
            ghost = os.urandom(4096)  # never staged
            ghost_name = f"{args.name}-missing-{uuid.uuid4().hex[:8]}"
            LEDGER.page(ghost_name)
            gdata, _ = command_data(ghost_name, uuid.uuid4().hex, ghost)
            ghost_command_id = str(uuid.uuid4())
            greply = await send_and_wait(nc, gdata, args, ghost_command_id)
            check("missing-ref reply arrived", greply is not None)
            if greply is not None:
                gstate = greply["data"]["state"]
                error = greply["data"].get("error") or {}
                print(f"reply state     {gstate}")
                print(f"reply error     code={error.get('code')} retryable={error.get('retryable')}")
                check("missing ref is failed", gstate == "failed")
                check("error code is staged_blob_missing", error.get("code") == "staged_blob_missing")
                check("error is retryable", error.get("retryable") is True)
                ghost_url = f"{PUBLIC}/projects/bloodbank/{gdata['artifact']['url_date']}/{ghost_name}/index.html"
                status, _ = anonymous_get(ghost_url)
                check("nothing published for the missing-ref command", status in (403, 404))
                # Clean up: the failed row is not final. Stage the blob, wait out the dedupe window and
                # resend the same command_id so the row ends final (parity `command` leg stays at 0).
                stage(args.alias, ghost)
                print(f"  waiting {DEDUPE_WINDOW_S + 5}s so the resend is outside the stream dedupe window")
                time.sleep(DEDUPE_WINDOW_S + 5)
                rreply = await send_and_wait(nc, gdata, args, ghost_command_id)
                check("resend after re-staging arrived", rreply is not None)
                if rreply is not None:
                    print(f"resend state    {rreply['data']['state']}")
                    check("the resend of the ghost command is published (the row is final)",
                          rreply["data"]["state"] == "published")
                    status, _ = anonymous_get(ghost_url)
                    check("the re-staged ghost is served", status == 200)
    finally:
        await nc.close()
    LEDGER.sweep()
    check("cleanup: every probe page is deleted through the service and retired from the vault", LEDGER.all_clean())
    return 0 if all(ok for _, ok in checks) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4222)
    ap.add_argument("--alias", default="delo", help="mc alias used to stage the blob")
    ap.add_argument("--mib", type=int, default=3, help="size of the staged blob in MiB")
    ap.add_argument("--name", default="staging-proof")
    ap.add_argument("--negatives", action="store_true", help="also send a ref to a never-staged blob")
    ap.add_argument("--timeout", type=float, default=60.0)
    return asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
