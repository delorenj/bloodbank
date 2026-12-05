#!/usr/bin/env python3
"""Live proof for artifact-service story 3.2: the service encodes video (no R2 write, no unit needed).

Drives the real ``Pipeline`` with the real ``VideoEncoder`` / ``SubprocessRunner`` (ffprobe, ffmpeg, and
``heavy`` when it is installed), a file-backed staging port, ``LocalVideoSink(<out>)``, a recording
bus and a temp ledger. A short clip (generated, or ``--source``) goes in as a staged ref; the proof
asserts the bus saw ``accepted`` then ``published``, the fact validates and lists the outputs, the
transcode ran under ``heavy``, and the work dir is gone. It then serves ``<out>`` over ``http.server``
(extensionless names as text/html, like v.delo.sh), fetches the page, resolves its ``<video src>``
relative to the page URL and fully decodes it with ``ffmpeg -f null``. Evidence JSON (ids, states, digests,
no bytes) goes to ``ops/live/evidence/artifact-service-3-2/video-encode-proof.json``.

  ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-video-encode-proof.py \\
      [--source clip.mp4] [--out DIR] [--no-heavy] [--keep]
"""
from __future__ import annotations

import argparse
import copy
import functools
import hashlib
import http.server
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SERVICE = REPO / "services" / "artifact-service"
FIXTURE = REPO / "services" / "agent-hooks" / "tests" / "fixtures" / "project.artifact.create.command.video.json"
EVIDENCE = Path(__file__).resolve().parent / "evidence" / "artifact-service-3-2" / "video-encode-proof.json"
sys.path.insert(0, str(SERVICE))

from artifact_service import contract  # noqa: E402
from artifact_service.ledger import Ledger  # noqa: E402
from artifact_service.pipeline import Pipeline, Ports  # noqa: E402
from artifact_service.policy import ContentPolicy  # noqa: E402
from artifact_service.video import LocalVideoSink, SubprocessRunner, VideoEncoder  # noqa: E402
from core.validate import validate_envelope  # noqa: E402

results: list[dict] = []


def check(label: str, ok: bool, detail: str = "") -> bool:
    results.append({"check": label, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" ({detail})" if detail else ""))
    return bool(ok)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FileStaging:
    """The staging port over a directory of ``<sha256>`` blobs."""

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
        self.progress_calls = 0
        self.acked = 0
        self.naks: list[float] = []

    def ack(self) -> None:
        self.acked += 1

    def nak(self, delay: float) -> None:
        self.naks.append(delay)

    def progress(self) -> None:
        self.progress_calls += 1


class Unused:
    """The page/file Store, Verifier: a video command never reaches them."""

    def __getattr__(self, name):
        raise AssertionError(f"the page/file path was used ({name})")


def make_clip(path: Path) -> None:
    """A 2 s mpeg4/mp3 clip in matroska: h264/aac only after the service encodes it."""
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=24:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "mpeg4", "-c:a", "libmp3lame", "-shortest", str(path)],
        check=True,
    )


def build_command(name: str, token: str, blobs: dict[str, tuple[bytes, str]], source_name: str, staging: FileStaging) -> dict:
    env = copy.deepcopy(json.loads(FIXTURE.read_text()))
    cid = str(uuid.uuid4())
    env["id"] = env["command_id"] = env["correlationid"] = cid
    data = env["data"]
    art = data["artifact"]
    art["name"] = name
    entries = []
    for path, (raw, media) in blobs.items():
        digest = staging.add(raw)
        entries.append({"path": path, "sha256": digest, "bytes": len(raw), "media_type": media, "ref": f"sha256:{digest}"})
    by_path = {e["path"]: e for e in entries}
    art["files"] = entries
    art["entry"] = source_name
    art["manifest_sha256"] = contract.project_artifact_manifest_sha256(entries)
    art["video"] = {
        "title": "Proof clip: the service encodes video",
        "description": "Generated by artifact-service-video-encode-proof.py.",
        "poster": {"at_seconds": 0.5},
        "captions": {"ref": by_path["captions.srt"]["ref"]},
        "indexable": False,
        "burn_title": False,
        "encode": "auto",
        "token": token,
        "token_source": "minted",
    }
    data["origin"]["requested_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    env["idempotency_key"] = contract.project_artifact_create_idempotency_key(data)
    return env


class PageServer(http.server.SimpleHTTPRequestHandler):
    """Static files; an extensionless name is the player page (text/html), as on v.delo.sh."""

    def guess_type(self, path):
        return "text/html; charset=utf-8" if "." not in Path(path).name else super().guess_type(path)

    def log_message(self, *args):
        pass


def fetch(url: str) -> tuple[int, str, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, "", b""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", help="a video or audio file to encode (default: a generated 2 s clip)")
    ap.add_argument("--out", help="the sink directory (default: a temp dir, removed unless --keep)")
    ap.add_argument("--no-heavy", action="store_true", help="do not run the transcode under heavy")
    ap.add_argument("--keep", action="store_true", help="keep the work files and the sink directory")
    args = ap.parse_args()
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        print("FAIL ffmpeg/ffprobe are not installed")
        return 1

    scratch = Path(tempfile.mkdtemp(prefix="video-encode-proof-"))
    out_dir = Path(args.out).resolve() if args.out else scratch / "sink"
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        source = Path(args.source).expanduser() if args.source else scratch / "clip.mkv"
        if not args.source:
            make_clip(source)
        staging_dir = scratch / "staging"
        staging_dir.mkdir()
        staging = FileStaging(staging_dir)
        srt = b"1\n00:00:00,000 --> 00:00:01,500\nProof captions\n"
        token = uuid.uuid4().hex[:16]
        name = "video-encode-proof"
        env = build_command(
            name, token,
            {source.name: (source.read_bytes(), "application/octet-stream"), "captions.srt": (srt, "application/x-subrip")},
            source.name, staging,
        )

        work_root = scratch / "work"
        encoder = VideoEncoder(work_root, runner=SubprocessRunner(), heavy=None if args.no_heavy else _auto_heavy())
        bus = RecordingBus()
        ledger = Ledger(scratch / "state.sqlite3")
        ports = Ports(store=Unused(), verifier=Unused(), bus=bus, policy=ContentPolicy(), staging=staging,
                      video=LocalVideoSink(out_dir), encoder=encoder)
        pipeline = Pipeline(ledger, ports)
        runner_calls: list[list[str]] = []
        real_run = encoder.runner.run

        def spy(argv, **kw):
            runner_calls.append(list(argv))
            return real_run(argv, **kw)

        encoder.runner.run = spy
        delivery = Delivery(env)
        outcome = pipeline.handle(delivery)

        states = [r["data"]["state"] for r in bus.replies]
        check("accepted then published", states == ["accepted", "published"], str(states))
        check("delivery acked, never naked", delivery.acked == 1 and not delivery.naks)
        check("progress sent while the encoder ran", delivery.progress_calls > 2, f"{delivery.progress_calls} calls")
        transcodes = [c for c in runner_calls if "libx264" in c]
        want_heavy = encoder.heavy
        check("transcode ran", len(transcodes) == 1)
        if want_heavy:
            check("transcode argv starts with heavy", bool(transcodes) and transcodes[0][:2] == [want_heavy, "ffmpeg"], want_heavy)
        check("work dir removed", not any(work_root.iterdir()) if work_root.exists() else True)

        fact = bus.facts[0] if bus.facts else None
        ok_fact = False
        if fact:
            validate_envelope(fact)
            files = fact["data"]["artifact"]["files"]
            ok_fact = (
                fact["data"]["artifact"]["host"] == "r2-video"
                and sorted(f["path"] for f in files) == sorted(k.split("/", 1)[1] for k in LocalVideoSink(out_dir).list_keys(token + "/"))
                and all(LocalVideoSink(out_dir).sha256(f"{token}/{f['path']}") == f["sha256"] for f in files)
            )
        check("fact validates and lists exactly the outputs", ok_fact)
        for doc in bus.replies:
            validate_envelope(doc)
        check("replies validate", True)

        entry = bus.replies[-1]["data"]["artifact"]["entry_url"] if bus.replies else ""
        check("entry URL is v.delo.sh/<token>/<name>", entry == f"https://v.delo.sh/{token}/{name}", entry)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(PageServer, directory=str(out_dir)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        local = f"http://127.0.0.1:{server.server_address[1]}/{token}/{name}"
        decoded = False
        try:
            status, ctype, page = fetch(local)
            html = page.decode("utf-8", "replace")
            check("page served as text/html", status == 200 and ctype.startswith("text/html"), f"{status} {ctype}")
            src = re.search(r'<source src="([^"]+)"', html)
            poster = re.search(r'poster="([^"]+)"', html)
            check("player src and poster are bare relative filenames",
                  bool(src and poster) and not re.match(r"[a-z]+:|/", src.group(1)) and not re.match(r"[a-z]+:|/", poster.group(1)))
            check("og tags are absolute under v.delo.sh", f"https://v.delo.sh/{token}/" in html and 'property="og:image"' in html)
            if src:
                video_url = urllib.parse.urljoin(local, src.group(1))
                status, ctype, body = fetch(video_url)
                mp4 = scratch / "served.mp4"
                mp4.write_bytes(body)
                decode = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(mp4), "-f", "null", "-"],
                                        capture_output=True, text=True)
                streams = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(mp4)],
                    capture_output=True, text=True).stdout.split()
                decoded = status == 200 and decode.returncode == 0 and "h264" in streams
                check("served video decodes end to end (h264 in an mp4)", decoded, f"{status} {ctype} streams={streams}")
            if poster:
                status, ctype, body = fetch(urllib.parse.urljoin(local, poster.group(1)))
                check("poster is served as an image", status == 200 and ctype.startswith("image/") and body[:2] == b"\xff\xd8")
        finally:
            server.shutdown()

        evidence = {
            "story": "3.2",
            "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "command_id": env["command_id"],
            "idempotency_key": env["idempotency_key"],
            "states": states,
            "outcome": outcome.state,
            "fact_id": fact["id"] if fact else None,
            "outputs": [{k: f[k] for k in ("path", "sha256", "bytes", "media_type")} for f in fact["data"]["artifact"]["files"]] if fact else [],
            "heavy": want_heavy,
            "checks": results,
        }
        EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE.write_text(json.dumps(evidence, indent=2) + "\n")
        print(f"evidence {EVIDENCE.relative_to(REPO)}")
        ledger.close()
        failed = [r for r in results if not r["ok"]]
        print("PASS all checks" if not failed else f"FAIL {len(failed)} check(s)")
        return 1 if failed else 0
    finally:
        if not args.keep:
            shutil.rmtree(scratch, ignore_errors=True)
        else:
            print(f"kept {scratch}")


def _auto_heavy():
    from artifact_service import video

    return video._find_heavy()


if __name__ == "__main__":
    raise SystemExit(main())
