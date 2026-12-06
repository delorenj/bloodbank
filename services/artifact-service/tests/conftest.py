"""Fakes for every pipeline port, a crash injector and command builders.

Nothing here imports nats-py or boto3. Commands are built by re-deriving the manifest and the
idempotency key from the story 1.1 fixtures (never edited), so every one passes the real contract.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from artifact_service import contract  # noqa: E402
from artifact_service.contract import (  # noqa: E402
    project_artifact_create_idempotency_key,
    project_artifact_manifest_sha256,
)
from artifact_service.ledger import Ledger  # noqa: E402
from artifact_service.video import RunResult, RunnerTimeout, VideoEncoder  # noqa: E402
from artifact_service.pipeline import (  # noqa: E402
    Pipeline,
    Ports,
    Refusal,
    StagedBlobMissing,
)

FIXTURES = ROOT.parent / "agent-hooks" / "tests" / "fixtures"
T0 = datetime(2026, 12, 4, 16, 0, 0, tzinfo=timezone.utc)
PUBLIC = "https://s3.delo.sh"

DEFAULT_FILES = {
    "index.html": "<!doctype html><title>Contract probe</title><p>create</p>\n",
    "assets/style.css": "body{margin:0}\n",
}
_MEDIA = {".html": "text/html", ".css": "text/css", ".txt": "text/plain", ".json": "application/json"}


class Crash(BaseException):
    """Simulated process death: not an Exception, so nothing in the pipeline may swallow it."""


class Chaos:
    """Arm a crash at a named point; it fires once (the restart must not crash again)."""

    def __init__(self) -> None:
        self.armed: dict[str, int] = {}

    def arm(self, point: str, after: int = 0) -> None:
        self.armed[point] = after

    def hit(self, point: str) -> None:
        if point in self.armed:
            if self.armed[point] == 0:
                del self.armed[point]
                raise Crash(point)
            self.armed[point] -= 1


# --------------------------------------------------------------------------- fakes


class FakeDelivery:
    def __init__(self, payload, num_delivered=1, headers=None, log=None, chaos=None, stream_seq=None):
        if not isinstance(payload, (bytes, bytearray)):
            payload = payload if isinstance(payload, str) else json.dumps(payload)
            payload = payload.encode("utf-8")
        self.payload = bytes(payload)
        self.num_delivered = num_delivered
        self.headers = headers or {}
        self.stream_seq = stream_seq
        self.log = log if log is not None else []
        self.chaos = chaos or Chaos()
        self.acked = 0
        self.naks: list[float] = []
        self.progress_calls = 0

    def ack(self):
        self.chaos.hit("ack")
        self.log.append("ack")
        self.acked += 1

    def nak(self, delay):
        self.log.append("nak")
        self.naks.append(delay)

    def progress(self):
        self.progress_calls += 1


class FakeStore:
    def __init__(self, log=None, chaos=None):
        self.log = log if log is not None else []
        self.chaos = chaos or Chaos()
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.put_count = 0
        self.fail_put: Exception | None = None
        self.gate: threading.Event | None = None  # block put until set (concurrency tests)
        self.gate_match: str | None = None  # only block keys containing this text
        self.entered = threading.Event()
        self._lock = threading.Lock()
        self._seq: dict[tuple[str, str], int] = {}

    def seed(self, host, key, data=b"stale"):
        self.objects[(host, key)] = (data, "text/plain")

    def put(self, host, key, data, content_type):
        self.log.append("put")
        if self.gate is not None and (self.gate_match is None or self.gate_match in key):
            self.entered.set()
            assert self.gate.wait(10), "test gate never opened"
        self.chaos.hit("put")
        if self.fail_put is not None:
            raise self.fail_put
        with self._lock:
            self.objects[(host, key)] = (bytes(data), content_type)
            self.put_count += 1
            self._seq[(host, key)] = self.put_count

    def list_keys(self, host, prefix):
        self.log.append("list")
        self.chaos.hit("list")
        with self._lock:
            return sorted(k for (h, k) in self.objects if h == host and k.startswith(prefix))

    def list_objects(self, host, prefix):
        """(key, put time) like the real stores; times step one second per put, from T0."""
        with self._lock:
            return sorted(
                (k, T0 + timedelta(seconds=self._seq.get((h, k), 0)))
                for (h, k) in self.objects
                if h == host and k.startswith(prefix)
            )

    def delete(self, host, key):
        self.log.append("delete")
        self.chaos.hit("delete")
        with self._lock:
            self.objects.pop((host, key), None)

    def keys(self, host="minio-projects"):
        with self._lock:
            return sorted(k for (h, k) in self.objects if h == host)


class FakeVerifier:
    def __init__(self, store, log=None, chaos=None):
        self.store = store
        self.log = log if log is not None else []
        self.chaos = chaos or Chaos()
        self.corrupt = False

    def sha256(self, host, key):
        self.log.append("verify")
        self.chaos.hit("verify")
        found = self.store.objects.get((host, key))
        if found is None:
            return None
        digest = hashlib.sha256(found[0]).hexdigest()
        return "0" * 64 if self.corrupt else digest


class FakeBus:
    """Replies are kept in order; facts are deduped by Nats-Msg-Id like JetStream."""

    def __init__(self, log=None, chaos=None):
        self.log = log if log is not None else []
        self.chaos = chaos or Chaos()
        self.replies: list[tuple[bytes, str]] = []
        self.reply_subjects: list[str | None] = []  # the subject each reply went out on (parallel to replies)
        self.fact_publishes: list[tuple[bytes, str]] = []
        self.fact_subjects: list[str | None] = []
        self.facts_by_id: dict[str, bytes] = {}
        self.fail_fact: Exception | None = None
        self.fail_reply: Exception | None = None

    def publish_reply(self, payload, msg_id, subject=None):
        self.chaos.hit("reply.before")
        if self.fail_reply is not None:
            raise self.fail_reply
        self.log.append("reply")
        self.replies.append((bytes(payload), msg_id))
        self.reply_subjects.append(subject)

    def publish_fact(self, payload, msg_id, subject=None):
        self.chaos.hit("fact.before")
        if self.fail_fact is not None:
            raise self.fail_fact
        self.log.append("fact")
        self.fact_publishes.append((bytes(payload), msg_id))
        self.fact_subjects.append(subject)
        self.facts_by_id.setdefault(msg_id, bytes(payload))
        self.chaos.hit("fact.after")

    def reply_docs(self):
        return [json.loads(p) for p, _ in self.replies]

    def fact_docs(self):
        return [json.loads(p) for p in self.facts_by_id.values()]


class FakePolicy:
    def __init__(self, log=None, chaos=None):
        self.log = log if log is not None else []
        self.chaos = chaos or Chaos()
        self.refusal: Refusal | None = None
        self.calls = 0

    def check(self, view, items, progress=None):
        self.log.append("policy")
        self.chaos.hit("policy")
        self.calls += 1
        self.last_items = list(items)
        return self.refusal


class FakeHubs:
    def __init__(self, log=None, chaos=None):
        self.log = log if log is not None else []
        self.chaos = chaos or Chaos()
        self.raises: Exception | None = None
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self.dwell = 0.0
        self.barrier: threading.Barrier | None = None  # passes only if callers overlap
        self._lock = threading.Lock()

    def rewrite(self, view):
        self.log.append("hubs")
        self.chaos.hit("hubs")
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls += 1
        try:
            if self.dwell:
                threading.Event().wait(self.dwell)
            if self.barrier is not None:
                self.barrier.wait(5)
            if self.raises is not None:
                raise self.raises
            return {
                "date_index_url": f"{PUBLIC}/projects/{view.slug}/{view.url_date}/index-0a1b2c3d4e5f6a7b.html",
                "project_index_url": f"{PUBLIC}/projects/{view.slug}/index-0a1b2c3d4e5f6a7b.html",
            }
        finally:
            with self._lock:
                self.active -= 1


class FakeStaging:
    def __init__(self, log=None, chaos=None):
        self.log = log if log is not None else []
        self.chaos = chaos or Chaos()
        self.blobs: dict[str, bytes] = {}

    def add(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        self.blobs[digest] = data
        return digest

    def fetch(self, sha256):
        self.log.append("stage")
        self.chaos.hit("stage")
        if sha256 not in self.blobs:
            raise StagedBlobMissing(sha256)
        return self.blobs[sha256]

    def fetch_to(self, sha256, dest):
        self.log.append("stage")
        self.chaos.hit("stage")
        self.fetch_to_calls = getattr(self, "fetch_to_calls", 0) + 1
        if sha256 not in self.blobs:
            raise StagedBlobMissing(sha256)
        dest.write_bytes(self.blobs[sha256])


class FakeVideoSink:
    """The ``VideoSink`` port over a dict: key -> (bytes, content type, cache control). Like R2 it
    stores the sha256 it was given with the object and answers ``sha256(key)`` from it."""

    def __init__(self, log=None, chaos=None):
        self.log = log if log is not None else []
        self.chaos = chaos or Chaos()
        self.objects: dict[str, tuple[bytes, str, str]] = {}
        self.shas: dict[str, str] = {}
        self.stamps: dict[str, int] = {}
        self.put_keys: list[str] = []
        self.put_count = 0
        self.put_delay = 0.0  # seconds a put blocks (a slow upload)
        self.deletes: list[str] = []
        self.fail_put: Exception | None = None
        self.fail_put_key = None  # a predicate on the key: only matching puts raise ``fail_put``
        self.fail_find: Exception | None = None
        self.find_calls = 0
        self.find_barrier: threading.Barrier | None = None  # passes only if resolvers overlap
        self.corrupt = False

    def put_file(self, key, path, content_type, cache_control, sha256):
        self.log.append("vput")
        self.chaos.hit("vput")
        if self.put_delay:
            threading.Event().wait(self.put_delay)
        if self.fail_put is not None and (self.fail_put_key is None or self.fail_put_key(key)):
            raise self.fail_put
        self.objects[key] = (Path(path).read_bytes(), content_type, cache_control)
        self.shas[key] = sha256
        self.stamps[key] = len(self.put_keys) + 1
        self.put_keys.append(key)
        self.put_count += 1

    def list_keys(self, prefix):
        self.log.append("vlist")
        return sorted(k for k in self.objects if k.startswith(prefix))

    def delete(self, key):
        self.log.append("vdelete")
        self.chaos.hit("vdelete")
        self.deletes.append(key)
        self.objects.pop(key, None)
        self.shas.pop(key, None)

    def sha256(self, key):
        self.log.append("vverify")
        found = self.objects.get(key)
        if found is None:
            return None
        if self.corrupt:
            return "0" * 64
        return self.shas.get(key) or hashlib.sha256(found[0]).hexdigest()

    def find_token(self, name):
        self.log.append("vfind")
        self.find_calls += 1
        if self.fail_find is not None:
            raise self.fail_find
        if self.find_barrier is not None:
            self.find_barrier.wait(5)
        hits = []
        for key in self.objects:
            token, _, rest = key.partition("/")
            if rest == name and len(token) >= 16:
                hits.append((self.stamps.get(key, 0), token))
        return max(hits)[1] if hits else None

    def find_tokens(self, name):
        self.log.append("vfind")
        self.find_calls += 1
        if self.fail_find is not None:
            raise self.fail_find
        hits = []
        for key in self.objects:
            token, _, rest = key.partition("/")
            if rest == name and len(token) >= 16:
                hits.append((self.stamps.get(key, 0), token))
        return [token for _, token in sorted(set(hits))]

    def keys(self):
        return sorted(self.objects)


class FakePurger:
    """The ``Purger`` port: records every call's URL list; ``fail_when`` (a predicate on the URL list)
    makes the matching calls raise."""

    def __init__(self, log=None):
        self.log = log if log is not None else []
        self.calls: list[list[str]] = []
        self.fail_when = None

    def purge(self, urls):
        self.log.append("purge")
        self.calls.append(list(urls))
        if self.fail_when is not None and self.fail_when(list(urls)):
            raise RuntimeError("purge failed")


class FakeVideoCheck:
    """The ``VideoCheck`` port: reads the public URL from the sink's own objects (so a hash or a
    length that differs from the bytes written raises), and records every call."""

    def __init__(self, sink, base="https://v.delo.sh", log=None):
        self.sink = sink
        self.base = base
        self.log = log if log is not None else []
        self.calls: list[tuple[str, str, int, bool]] = []
        self.fail: Exception | None = None
        self.fail_when = None  # a predicate on (url, full): only those checks raise

    def check(self, url, sha256, size, full):
        import urllib.parse

        self.log.append("vcheck")
        self.calls.append((url, sha256, size, full))
        if self.fail is not None and (self.fail_when is None or self.fail_when(url, full)):
            raise self.fail
        key = urllib.parse.unquote(url[len(self.base) + 1 :])
        found = self.sink.objects.get(key)
        if found is None:
            raise RuntimeError("public check: HTTP 404")
        if len(found[0]) != size:
            raise RuntimeError("public check: Content-Length differs")
        if full and hashlib.sha256(found[0]).hexdigest() != sha256:
            raise RuntimeError("public check: bytes differ")


def probe_json(*, vcodec="hevc", pix_fmt="yuv420p10le", width=3840, height=2160, acodec="aac",
               duration=12.0, kbps=8000, size=48_000_000, audio_only=False, streams=None) -> str:
    """ffprobe's ``-print_format json`` output for a source with the given shape."""
    if streams is None:
        streams = []
        if not audio_only:
            streams.append({"index": 0, "codec_type": "video", "codec_name": vcodec, "pix_fmt": pix_fmt,
                            "width": width, "height": height, "sample_aspect_ratio": "1:1"})
        if acodec:
            streams.append({"index": len(streams), "codec_type": "audio", "codec_name": acodec})
    return json.dumps({"streams": streams,
                       "format": {"duration": str(duration), "bit_rate": str(kbps * 1000), "size": str(size)}})


class FakeRunner:
    """The ``Runner`` port. ffprobe answers from ``source_probe`` (the staged input) or
    ``output_probe`` (``video.mp4`` in the work dir); ffmpeg writes a deterministic file at its last
    argument. ``overrides`` are (predicate on argv, RunResult | exception) pairs checked first."""

    def __init__(self, log=None, chaos=None):
        self.log = log if log is not None else []
        self.chaos = chaos or Chaos()
        self.calls: list[list[str]] = []
        self.source_probe = probe_json()
        self.output_probe = probe_json(vcodec="h264", pix_fmt="yuv420p", width=1920, height=1080, size=9_000_000)
        self.overrides: list = []
        self.crash_encode = False  # leave a partial output and die (a BaseException) once
        # Output bytes normally hash the whole argv (paths included, so every workspace differs).
        # content_keyed hashes each input FILE by its bytes instead: the same source encodes to the
        # same bytes in any workspace, like real ffmpeg does (a republish re-uses unchanged media).
        self.content_keyed = False

    @staticmethod
    def tool(argv):
        argv = list(argv)
        return argv[1:] if argv[0] not in ("ffmpeg", "ffprobe") else argv

    def encodes(self):
        return [c for c in self.calls if "libx264" in c]

    def run(self, argv, *, timeout, tick):
        self.calls.append(list(argv))
        self.log.append("run")
        tick()
        for match, result in self.overrides:
            if match(argv):
                if isinstance(result, BaseException):
                    raise result
                return result
        argv_t = self.tool(argv)
        if argv_t[0] == "ffprobe":
            if "-select_streams" in argv_t:
                return RunResult(0, "1280,720\n", "")
            target = Path(argv_t[-1])
            return RunResult(0, self.output_probe if target.name == "video.mp4" else self.source_probe, "")
        if "-filters" in argv_t:
            return RunResult(0, " T.. zscale V->V Apply resizing\n", "")
        dst = Path(argv_t[-1])
        keyed = argv_t[:-1]
        if self.content_keyed:
            keyed = [_content_key(a) for a in keyed]
        if dst.name == "video.mp4":
            if self.crash_encode and "libx264" in argv_t:
                self.crash_encode = False
                dst.write_bytes(b"partial")
                raise Crash("encode")
            dst.write_bytes(b"FAKE-MP4:" + hashlib.sha256(" ".join(keyed).encode()).digest())
        elif dst.suffix == ".jpg":
            dst.write_bytes(b"FAKE-JPG:" + " ".join(keyed).encode())
        elif dst.suffix == ".vtt":
            dst.write_bytes(b"WEBVTT\n\n00:00.000 --> 00:01.000\nhi\n")
        return RunResult(0, "", "")


class RecordingLedger(Ledger):
    """Records the ledger steps of AD-10 and can crash at the commit."""

    def __init__(self, path, log, chaos):
        super().__init__(path)
        self.log = log
        self.chaos = chaos

    def final_reply(self, command_id):
        self.log.append("ledger")
        return super().final_reply(command_id)

    def head(self, location):
        self.log.append("head")
        return super().head(location)

    def commit(self, **kwargs):
        self.log.append("commit")
        self.chaos.hit("commit.before")
        return super().commit(**kwargs)


# --------------------------------------------------------------------------- commands


def _media_type(path: str) -> str:
    return _MEDIA.get(Path(path).suffix, "application/octet-stream")


def make_command(
    *,
    files: dict | None = None,
    name: str = "contract-probe-artifact-create",
    command_id: str | None = None,
    requested_at: str = "2026-12-04T16:00:00Z",
    title: str | None = "Contract probe: artifact create",
    entry: str | None = None,
    index: bool = True,
    share: bool = False,
    private: bool = False,
    token: str = "0123456789abcdef0123456789abcdef",
    refs: set | frozenset = frozenset(),
    media_types: dict | None = None,
    url_date: str = "2026-12-04",
    slug: str = "bloodbank",
    allow_link: tuple | list = (),
) -> dict:
    """A valid artifact.create command. ``files`` maps path -> str | bytes; paths in ``refs``
    are sent as claim-check refs (the test stages the blob), the rest inline."""
    base = json.loads((FIXTURES / "project.artifact.create.command.inline.json").read_text())
    env = copy.deepcopy(base)
    cid = command_id or str(uuid.uuid4())
    env["id"] = env["command_id"] = env["correlationid"] = cid
    env["ordering_key"] = f"project:{slug}"
    data = env["data"]
    data["project"] = {"slug": slug, "name": slug}
    art = data["artifact"]
    art["name"] = name
    if title is None:
        art.pop("title", None)
    else:
        art["title"] = title
    if share:
        art["audience"] = "external"
        art.pop("url_date", None)
        art["share_token"] = token
    elif private:
        art["audience"] = "private"
        art.pop("url_date", None)
    else:
        art["url_date"] = url_date
    entries = []
    for path, content in (files if files is not None else DEFAULT_FILES).items():
        raw = content if isinstance(content, bytes) else content.encode("utf-8")
        item = {
            "path": path,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
            "media_type": (media_types or {}).get(path) or _media_type(path),
        }
        if path in refs:
            item["ref"] = f"sha256:{item['sha256']}"
        else:
            try:
                item["inline"] = {"encoding": "utf8", "data": raw.decode("utf-8")}
            except UnicodeDecodeError:
                item["inline"] = {"encoding": "base64", "data": base64.b64encode(raw).decode()}
        entries.append(item)
    art["files"] = entries
    art["entry"] = entry or ("index.html" if "index.html" in (files or DEFAULT_FILES) else entries[0]["path"])
    art["manifest_sha256"] = project_artifact_manifest_sha256(entries)
    data["options"] = {"index": index, "allow_link": list(allow_link)}
    data["origin"]["requested_at"] = requested_at
    env["idempotency_key"] = project_artifact_create_idempotency_key(data)
    return env


def make_delete_command(
    *,
    host: str = "minio-projects",
    name: str = "contract-probe-artifact-create",
    command_id: str | None = None,
    requested_at: str = "2026-12-04T17:00:00Z",
    slug: str = "bloodbank",
    url_date: str = "2026-12-04",
    token: str = "0123456789abcdef0123456789abcdef",
) -> dict:
    """A valid ``artifact.delete`` command for ``host``, re-derived from the story 5.3 fixtures."""
    fixture = {
        "minio-projects": "projects", "minio-share": "share", "minio-private": "private", "r2-video": "video",
    }[host]
    env = copy.deepcopy(json.loads((FIXTURES / f"project.artifact.delete.command.{fixture}.json").read_text()))
    cid = command_id or str(uuid.uuid4())
    env["id"] = env["command_id"] = env["correlationid"] = cid
    env["ordering_key"] = f"project:{slug}"
    data = env["data"]
    data["project"] = {"slug": slug, "name": slug}
    art = data["artifact"]
    art["name"] = name
    if host == "minio-projects":
        art["url_date"] = url_date
    elif host == "minio-share":
        art["share_token"] = token
    data["origin"]["requested_at"] = requested_at
    env["idempotency_key"] = contract.project_artifact_delete_idempotency_key(data)
    return env


VIDEO_SOURCE = b"RAW-VIDEO-SOURCE\x00" * 64
VIDEO_POSTER = b"\xff\xd8poster-bytes" * 8
VIDEO_CAPTIONS = b"1\n00:00:00,000 --> 00:00:01,000\nhello\n"
VIDEO_TOKEN = "a3f09c21b7d84e65"


def make_video_command(
    rig=None,
    *,
    source: bytes = VIDEO_SOURCE,
    source_name: str = "talk.mp4",
    poster: bytes | None = VIDEO_POSTER,
    captions: bytes | None = VIDEO_CAPTIONS,
    captions_name: str = "captions.srt",
    at_seconds: float | None = None,
    name: str = "contract-probe-video",
    token: str = VIDEO_TOKEN,
    command_id: str | None = None,
    requested_at: str = "2026-12-04T16:10:00Z",
    title: str = "Contract probe: video",
    description: str | None = "A source, a poster and captions through the one door.",
    encode: str = "auto",
    indexable: bool = False,
    burn_title: bool = False,
    slug: str = "bloodbank",
    captions_lang: str | None = None,
) -> dict:
    """A valid ``kind: video`` command (every file a staged ref), re-derived from the story 3.1
    fixture. With ``rig`` the blobs are staged so the pipeline can fetch them."""
    env = copy.deepcopy(json.loads((FIXTURES / "project.artifact.create.command.video.json").read_text()))
    cid = command_id or str(uuid.uuid4())
    env["id"] = env["command_id"] = env["correlationid"] = cid
    env["ordering_key"] = f"project:{slug}"
    data = env["data"]
    data["project"] = {"slug": slug, "name": slug}
    art = data["artifact"]
    art["name"] = name
    blobs = [(source_name, source, "video/mp4")]
    video = {"title": title, "indexable": indexable, "burn_title": burn_title, "encode": encode,
             "token": token, "token_source": "minted"}
    if description is not None:
        video["description"] = description
    entries = []
    refs = {}
    for path, raw, media in [*blobs, *([("poster.jpg", poster, "image/jpeg")] if poster is not None else []),
                             *([(captions_name, captions, "text/vtt" if captions_name.endswith(".vtt") else "application/x-subrip")]
                               if captions is not None else [])]:
        sha = hashlib.sha256(raw).hexdigest()
        entries.append({"path": path, "sha256": sha, "bytes": len(raw), "media_type": media, "ref": f"sha256:{sha}"})
        refs[path] = f"sha256:{sha}"
        if rig is not None:
            rig.staging.add(raw)
    if poster is not None:
        video["poster"] = {"ref": refs["poster.jpg"]}
    elif at_seconds is not None:
        video["poster"] = {"at_seconds": at_seconds}
    if captions is not None:
        video["captions"] = {"ref": refs[captions_name]}
        if captions_lang is not None:
            video["captions"]["lang"] = captions_lang
    art["video"] = video
    art["files"] = entries
    art["entry"] = source_name
    art["manifest_sha256"] = project_artifact_manifest_sha256(entries)
    data["origin"]["requested_at"] = requested_at
    env["idempotency_key"] = project_artifact_create_idempotency_key(data)
    return env


GALLERY_TOKEN = "5d1e0b97c4a3f862"
GALLERY_SOURCES = [b"RAW-TAKE-A\x00" * 64, b"RAW-TAKE-B\x00" * 64]


def make_gallery_command(
    rig=None,
    *,
    sources: list[bytes] | None = None,
    labels: list[str] | None = None,
    notes: list[str | None] | None = None,
    name: str = "contract-probe-gallery",
    token: str = GALLERY_TOKEN,
    command_id: str | None = None,
    requested_at: str = "2026-12-05T16:10:00Z",
    title: str = "Contract probe: gallery",
    description: str | None = None,
    encode: str = "auto",
    slug: str = "bloodbank",
) -> dict:
    """A valid ``kind: gallery`` command (each item a staged ref), re-derived from the story 3.1
    fixture: item ``i`` is the file ``take-<letter>.mp4``. With ``rig`` the blobs are staged."""
    env = copy.deepcopy(json.loads((FIXTURES / "project.artifact.create.command.gallery.json").read_text()))
    cid = command_id or str(uuid.uuid4())
    env["id"] = env["command_id"] = env["correlationid"] = cid
    env["ordering_key"] = f"project:{slug}"
    data = env["data"]
    data["project"] = {"slug": slug, "name": slug}
    sources = list(sources if sources is not None else GALLERY_SOURCES)
    labels = list(labels if labels is not None else [f"Take {chr(65 + i)}" for i in range(len(sources))])
    notes = list(notes if notes is not None else [None] * len(sources))
    art = data["artifact"]
    art["name"] = name
    entries, items = [], []
    for i, raw in enumerate(sources):
        path = f"take-{chr(97 + i)}.mp4"
        sha = hashlib.sha256(raw).hexdigest()
        entries.append({"path": path, "sha256": sha, "bytes": len(raw), "media_type": "video/mp4",
                        "ref": f"sha256:{sha}"})
        item = {"path": path, "label": labels[i]}
        if notes[i]:
            item["notes"] = notes[i]
        items.append(item)
        if rig is not None:
            rig.staging.add(raw)
    video = {"title": title, "indexable": False, "encode": encode, "token": token, "token_source": "explicit"}
    if description is not None:
        video["description"] = description
    art["video"] = video
    art["files"] = entries
    art["items"] = items
    art["entry"] = entries[0]["path"]
    art["manifest_sha256"] = project_artifact_manifest_sha256(entries)
    data["origin"]["requested_at"] = requested_at
    env["idempotency_key"] = project_artifact_create_idempotency_key(data)
    return env


def raw_bytes(files: dict, path: str) -> bytes:
    content = files[path]
    return content if isinstance(content, bytes) else content.encode("utf-8")


def view_of(env: dict):
    return contract.validate_command(env)


def manifest_keys(env: dict, host="minio-projects") -> list[str]:
    view = view_of(env)
    return sorted(view.prefix + f.path for f in view.files)


# --------------------------------------------------------------------------- rig


def _content_key(arg: str) -> str:
    """The sha256 of a file argument, else the argument itself. A filtergraph argument is not a path:
    Python 3.12's Path.is_file() raises ENAMETOOLONG on one (3.14 returns False), which made the
    audiogram test fail only on the 3.12 CI runner (DW-8)."""
    try:
        path = Path(arg)
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else arg
    except OSError:
        return arg


class Rig:
    """A pipeline over fakes. ``restart()`` builds a new Pipeline + Ledger on the same db,
    store and bus (a process restart: durable things survive, memory does not)."""

    def __init__(self, tmp_path, *, staging=True, hubs=True, recording=False, video=False):
        self.db = tmp_path / "state" / "state.sqlite3"
        self.log: list[str] = []
        self.chaos = Chaos()
        self.store = FakeStore(self.log, self.chaos)
        self.verifier = FakeVerifier(self.store, self.log, self.chaos)
        self.bus = FakeBus(self.log, self.chaos)
        self.policy = FakePolicy(self.log, self.chaos)
        self.hubs = FakeHubs(self.log, self.chaos) if hubs else None
        self.staging = FakeStaging(self.log, self.chaos) if staging else None
        self.recording = recording
        # video=True serves kind video: a sink, an encoder over a FakeRunner, and a fake disk
        self.video = video
        self.work_root = tmp_path / "work"
        self.vsink = FakeVideoSink(self.log, self.chaos) if video else None
        self.purger = FakePurger(self.log) if video else None
        self.vcheck = FakeVideoCheck(self.vsink, log=self.log) if video else None
        self.runner = FakeRunner(self.log, self.chaos) if video else None
        self.free = [10**13]  # bytes the fake disk reports free
        self.encoder = None
        self.pipeline = None
        self.ledger = None
        self.restart()

    def restart(self):
        if self.ledger is not None:
            self.ledger.close()
        self.ledger = (
            RecordingLedger(self.db, self.log, self.chaos) if self.recording else Ledger(self.db)
        )
        self.encoder = (
            VideoEncoder(
                self.work_root,
                runner=self.runner,
                heavy="/opt/fake/heavy",
                free_bytes=lambda _path: self.free[0],
            )
            if self.video
            else None
        )
        ports = Ports(
            store=self.store,
            verifier=self.verifier,
            bus=self.bus,
            policy=self.policy,
            hubs=self.hubs,
            staging=self.staging,
            clock=lambda: T0,
            video=self.vsink,
            encoder=self.encoder,
            purger=self.purger,
            video_check=self.vcheck,
        )
        self.pipeline = Pipeline(self.ledger, ports, public_base=PUBLIC)
        return self.pipeline

    def work_dirs(self) -> list[str]:
        return sorted(p.name for p in self.work_root.iterdir()) if self.work_root.is_dir() else []

    def states(self) -> list[str]:
        """The state of every reply the bus saw, in order."""
        return [doc["data"]["state"] for doc in self.bus.reply_docs()]

    def delivery(self, payload, n=1, headers=None, seq=None):
        return FakeDelivery(payload, n, headers, self.log, self.chaos, stream_seq=seq)

    def deliver(self, payload, n=1, headers=None, seq=None):
        delivery = self.delivery(payload, n, headers, seq)
        outcome = self.pipeline.handle(delivery)
        return outcome, delivery

    def stage(self, files: dict, refs):
        for path in refs:
            self.staging.add(raw_bytes(files, path))

    def table_text(self) -> str:
        """Every cell of every table as one string (for token/bytes leak checks)."""
        import sqlite3

        db = sqlite3.connect(self.db)
        try:
            chunks = []
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                for row in db.execute(f"SELECT * FROM {table}").fetchall():
                    chunks.append(repr(row))
            return "\n".join(chunks)
        finally:
            db.close()


@pytest.fixture
def rig(tmp_path):
    made = []

    def build(**kwargs):
        sub = tmp_path / f"rig{len(made)}"
        sub.mkdir()
        r = Rig(sub, **kwargs)
        made.append(r)
        return r

    yield build
    for r in made:
        r.ledger.close()


@pytest.fixture
def r(rig):
    return rig()


def assert_wire_valid(bus: FakeBus) -> None:
    """Every reply and every fact the service sent passes the real validator."""
    from core.validate import validate_envelope

    for doc in bus.reply_docs():
        validate_envelope(doc)
    for doc in bus.fact_docs():
        validate_envelope(doc)


# --------------------------------------------------------------------------- fact lineage (DW-2)

LINEAGE_MACHINE = "lineage-probe-host"
LINEAGE_AGENT = {"cli": "codex", "session_id": "11111111-2222-4333-8444-555555555555", "agent_name": "lineage-probe"}


def with_distinct_lineage(env: dict) -> dict:
    """The command with a correlationid that differs from its command_id and a non-fixture machine and
    agent, so a fact that copies any lineage field from the wrong place (the fixture, the command id,
    the reply) fails assert_fact_lineage. Origin is no part of either idempotency key."""
    env = copy.deepcopy(env)
    env["correlationid"] = str(uuid.uuid4())
    env["data"]["origin"]["machine"] = LINEAGE_MACHINE
    env["data"]["origin"]["agent"] = copy.deepcopy(LINEAGE_AGENT)
    return env


def assert_fact_lineage(fact: dict, command: dict) -> None:
    """A service fact names its command (docs/event-naming.md 11.4): correlationid carried over,
    causationid the command id, origin tool/machine/agent the command's, actor the service."""
    assert fact["correlationid"] == command["correlationid"], "fact correlationid is not the command's"
    assert fact["causationid"] == command["command_id"], "fact causationid is not the command id"
    origin, sent = fact["data"]["origin"], command["data"]["origin"]
    assert origin["basis"] == "artifact_service"
    assert origin["tool"] == sent["tool"]
    assert origin["machine"] == sent["machine"]
    assert origin.get("agent") == sent.get("agent")
    assert fact["actor"] == contract.SERVICE_ACTOR
    assert fact["actor"]["agent_id"] == "bloodbank.service.artifact-service"
