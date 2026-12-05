#!/usr/bin/env python3
"""Live proof for artifact-service story 3.3: R2 publish, Cloudflare purge and token authority.

Drives the real ``Pipeline`` with the real ``R2VideoSink`` (bucket ``video``), ``CloudflarePurge``,
``HttpsVideoCheck`` and ``VideoEncoder`` (ffmpeg, ffprobe, ``heavy`` when installed), a file-backed
staging port, a recording bus and a temp ledger. A 2 s generated clip is published as
``artifact-service-3-3-proof`` twice, with two different minted tokens (the second with a changed
title). The proof asserts both publishes end ``published``, the second reports ``url_changed`` with
the first one's URL, the R2 keys under the first token are exactly the second publish's outputs (and
the second token holds nothing), the public page at ``https://v.delo.sh/<token>/<name>`` is text/html
with the new title, and its ``<video src>`` decodes end to end with ``ffmpeg -f null``.

The credentials come from the environment, resolved by ``op run`` from the unit's env file:

  op run --env-file=ops/systemd/artifact-service/artifact-service.env.op -- \\
      ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-r2-publish-proof.py [--keep]

The proof removes the objects it wrote (everything under its token, and any leftover page of the
same name from an earlier aborted run) and purges their URLs; ``--keep`` leaves them. The evidence
JSON (ids, tokens, states, digests; no secrets, no bytes) goes to
``ops/live/evidence/artifact-service-3-3/r2-publish-proof.json``.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SERVICE = REPO / "services" / "artifact-service"
FIXTURE = REPO / "services" / "agent-hooks" / "tests" / "fixtures" / "project.artifact.create.command.video.json"
EVIDENCE = Path(__file__).resolve().parent / "evidence" / "artifact-service-3-3" / "r2-publish-proof.json"
sys.path.insert(0, str(SERVICE))
sys.path.insert(0, str(REPO / "services" / "agent-hooks"))

from artifact_service import contract  # noqa: E402
from artifact_service.adapters import r2_store  # noqa: E402
from artifact_service.adapters.https_verify import HttpsVideoCheck  # noqa: E402
from artifact_service.ledger import Ledger  # noqa: E402
from artifact_service.pipeline import Pipeline, Ports  # noqa: E402
from artifact_service.policy import ContentPolicy  # noqa: E402
from artifact_service.video import SubprocessRunner, VideoEncoder  # noqa: E402
from core.validate import validate_envelope  # noqa: E402

BASE = "https://v.delo.sh"
NAME = "artifact-service-3-3-proof"
AGENT = "artifact-service-proof/1"  # Cloudflare answers the default urllib agent with error 1010

results: list[dict] = []


def check(label: str, ok: bool, detail: str = "") -> bool:
    results.append({"check": label, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" ({detail})" if detail else ""))
    return bool(ok)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FileStaging:
    def __init__(self, root: Path) -> None:
        self.root = root

    def add(self, data: bytes) -> str:
        digest = sha(data)
        (self.root / digest).write_bytes(data)
        return digest

    def fetch(self, digest: str) -> bytes:
        return (self.root / digest).read_bytes()

    def fetch_to(self, digest: str, dest: Path) -> None:
        shutil.copyfile(self.root / digest, dest)


class RecordingBus:
    def __init__(self) -> None:
        self.replies: list[dict] = []
        self.facts: list[dict] = []

    def publish_reply(self, payload: bytes, msg_id: str, subject: str | None = None) -> None:
        self.replies.append(json.loads(payload))

    def publish_fact(self, payload: bytes, msg_id: str, subject: str | None = None) -> None:
        self.facts.append(json.loads(payload))


class Delivery:
    def __init__(self, envelope: dict) -> None:
        self.payload = json.dumps(envelope).encode()
        self.num_delivered = 1
        self.headers: dict = {}
        self.stream_seq = None
        self.acked = 0
        self.naks: list[float] = []

    def ack(self) -> None:
        self.acked += 1

    def nak(self, delay: float) -> None:
        self.naks.append(delay)

    def progress(self) -> None:
        pass


class Unused:
    def __getattr__(self, name):
        raise AssertionError(f"the page/file path was used ({name})")


def make_clip(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=24:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "mpeg4", "-c:a", "libmp3lame", "-shortest", str(path)],
        check=True,
    )


def build_command(token: str, title: str, source: Path, staging: FileStaging) -> dict:
    env = copy.deepcopy(json.loads(FIXTURE.read_text()))
    cid = str(uuid.uuid4())
    env["id"] = env["command_id"] = env["correlationid"] = cid
    data = env["data"]
    art = data["artifact"]
    art["name"] = NAME
    raw = source.read_bytes()
    digest = staging.add(raw)
    entries = [{"path": source.name, "sha256": digest, "bytes": len(raw), "media_type": "application/octet-stream",
                "ref": f"sha256:{digest}"}]
    art["files"] = entries
    art["entry"] = source.name
    art["manifest_sha256"] = contract.project_artifact_manifest_sha256(entries)
    art["video"] = {
        "title": title,
        "description": "Generated by artifact-service-r2-publish-proof.py.",
        "poster": {"at_seconds": 0.5},
        "indexable": False,
        "burn_title": False,
        "encode": "auto",
        "token": token,
        "token_source": "minted",
    }
    data["origin"]["requested_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    env["idempotency_key"] = contract.project_artifact_create_idempotency_key(data)
    return env


def fetch(url: str) -> tuple[int, str, bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=60) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, "", b""


def leftover_tokens(sink: r2_store.R2VideoSink) -> list[str]:
    """Tokens that hold a page called NAME (an earlier aborted run)."""
    found = []
    for key in sink.list_keys(""):
        token, _, rest = key.partition("/")
        if rest == NAME:
            found.append(token)
    return found


def remove_token(sink: r2_store.R2VideoSink, purger: r2_store.CloudflarePurge, token: str) -> list[str]:
    keys = sink.list_keys(token + "/")
    for key in keys:
        sink.delete(key)
    try:
        purger.purge([f"{BASE}/{key}" for key in keys])
    except r2_store.PurgeError as exc:
        print(f"note: purge after cleanup failed ({exc})")
    return keys


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--keep", action="store_true", help="leave the R2 objects and the scratch files in place")
    args = ap.parse_args()
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        print("FAIL ffmpeg/ffprobe are not installed")
        return 1
    env = dict(os.environ)
    try:
        client = r2_store.make_r2_client(env)
        purger = r2_store.purge_from_env(env)
    except Exception as exc:  # StorageConfigError: the message names variables, never values
        print(f"FAIL the R2/purge environment is incomplete: {exc}")
        return 1
    if client is None or purger is None:
        print("FAIL R2 and purge env are not set: run under `op run --env-file=ops/systemd/artifact-service/artifact-service.env.op --`")
        return 1

    sink = r2_store.R2VideoSink(client)
    scratch = Path(tempfile.mkdtemp(prefix="r2-publish-proof-"))
    tokens = [uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]]
    cleaned: list[str] = []
    try:
        for stale in leftover_tokens(sink):
            remove_token(sink, purger, stale)
            print("note: removed a leftover proof page from an earlier run")

        source = scratch / "clip.mkv"
        make_clip(source)
        staging_dir = scratch / "staging"
        staging_dir.mkdir()
        staging = FileStaging(staging_dir)
        bus = RecordingBus()
        ledger = Ledger(scratch / "state.sqlite3")
        ports = Ports(store=Unused(), verifier=Unused(), bus=bus, policy=ContentPolicy(), staging=staging,
                      video=sink, encoder=VideoEncoder(scratch / "work", runner=SubprocessRunner()),
                      purger=purger, video_check=HttpsVideoCheck())
        pipeline = Pipeline(ledger, ports, video_base=BASE)

        titles = ["Story 3.3 proof clip", "Story 3.3 proof clip (second publish, new title)"]
        outcomes = []
        for index, (token, title) in enumerate(zip(tokens, titles)):
            before = len(bus.replies)
            env_cmd = build_command(token, title, source, staging)
            delivery = Delivery(env_cmd)
            outcome = pipeline.handle(delivery)
            replies = bus.replies[before:]
            outcomes.append({"command_id": env_cmd["command_id"], "sent_token": token, "outcome": outcome.state,
                             "states": [r["data"]["state"] for r in replies], "replies": replies,
                             "acked": delivery.acked, "naks": len(delivery.naks)})
            check(f"publish {index + 1}: accepted then published",
                  outcomes[-1]["states"] == ["accepted", "published"], str(outcomes[-1]["states"]))
            check(f"publish {index + 1}: delivery acked, never naked", delivery.acked == 1 and not delivery.naks)
            for doc in replies:
                validate_envelope(doc)

        first, second = outcomes
        url1 = first["replies"][-1]["data"]["artifact"]["entry_url"]
        url2 = second["replies"][-1]["data"]["artifact"]["entry_url"]
        check("first publish lands at <base>/<token>/<name>", url1 == f"{BASE}/{tokens[0]}/{NAME}", url1)
        check("first publish does not report url_changed",
              not any(r["data"].get("url_changed") for r in first["replies"]))
        check("second publish reports url_changed", all(r["data"].get("url_changed") is True for r in second["replies"]))
        check("second publish keeps the first URL", url2 == url1, url2)
        check("the ledger binds the name to the first token", ledger.video_token(NAME) == tokens[0])
        overrides = ledger.token_overrides()
        check("one override row (sent token to kept token)", len(overrides) == 1, str(len(overrides)))

        fact = bus.facts[-1] if bus.facts else None
        outputs = sorted(f["path"] for f in fact["data"]["artifact"]["files"]) if fact else []
        keys = [k.split("/", 1)[1] for k in sink.list_keys(tokens[0] + "/")]
        check("R2 keys under the first token equal the second publish's outputs", bool(outputs) and sorted(keys) == outputs,
              f"{len(keys)} keys")
        check("the second token holds nothing", sink.list_keys(tokens[1] + "/") == [])
        if fact:
            validate_envelope(fact)
            check("fact host is r2-video and every output sha matches its R2 metadata",
                  fact["data"]["artifact"]["host"] == "r2-video" and all(
                      sink.sha256(f"{tokens[0]}/{f['path']}") == f["sha256"] for f in fact["data"]["artifact"]["files"]))

        status, ctype, page = fetch(url1)
        html = page.decode("utf-8", "replace")
        check("public page is text/html", status == 200 and ctype.startswith("text/html"), f"{status} {ctype}")
        check("public page carries the second publish's title", titles[1] in html)
        src = re.search(r'<source src="([^"]+)"', html)
        decoded = False
        if src:
            status, ctype, body = fetch(urllib.parse.urljoin(url1, src.group(1)))
            mp4 = scratch / "served.mp4"
            mp4.write_bytes(body)
            decode = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(mp4), "-f", "null", "-"],
                                    capture_output=True, text=True)
            streams = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(mp4)],
                                     capture_output=True, text=True).stdout.split()
            decoded = status == 200 and decode.returncode == 0 and "h264" in streams
            check("the video behind <video src> decodes end to end", decoded, f"{status} {ctype} streams={streams}")
        else:
            check("the player page has a <source src>", False)

        evidence = {
            "story": "3.3",
            "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "name": NAME,
            "base": BASE,
            "tokens": {"first": tokens[0], "second": tokens[1]},
            "publishes": [{k: v for k, v in o.items() if k != "replies"} for o in outcomes],
            "entry_urls": [url1, url2],
            "overrides": overrides,
            "outputs": [{k: f[k] for k in ("path", "sha256", "bytes", "media_type")} for f in fact["data"]["artifact"]["files"]] if fact else [],
            "left_in_place": bool(args.keep),
            "checks": results,
        }
        ledger.close()
        if not args.keep:
            cleaned = remove_token(sink, purger, tokens[0])
            check("cleanup removed every proof object", sink.list_keys(tokens[0] + "/") == [] and bool(cleaned))
            evidence["checks"] = results
        EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE.write_text(json.dumps(evidence, indent=2, default=str) + "\n")
        print(f"evidence {EVIDENCE.relative_to(REPO)}")
        failed = [r for r in results if not r["ok"]]
        print("PASS all checks" if not failed else f"FAIL {len(failed)} check(s)")
        return 1 if failed else 0
    finally:
        if not args.keep:
            for token in tokens:
                try:
                    remove_token(sink, purger, token)
                except Exception:
                    pass
            shutil.rmtree(scratch, ignore_errors=True)
        else:
            print(f"kept {scratch}")


if __name__ == "__main__":
    raise SystemExit(main())
