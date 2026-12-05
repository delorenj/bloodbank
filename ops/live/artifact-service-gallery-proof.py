#!/usr/bin/env python3
"""Live proof for artifact-service story 3.4: galleries through the one R2 writer.

Drives the real ``Pipeline`` with the real ``R2VideoSink`` (bucket ``video``), ``CloudflarePurge``,
``HttpsVideoCheck`` and ``VideoEncoder`` (ffmpeg, ffprobe, ``heavy`` when installed), a file-backed
staging port, a recording bus and a temp ledger. Two 2 s generated clips are published as the
gallery ``artifact-service-3-4-proof`` ("Take A" with notes, "Take B"), then the gallery is
republished with item B replaced by a different clip. The proof asserts both publishes end
``published`` with kind gallery at the same URL, the R2 keys under the token are exactly the second
fact's files (the old B keys gone, A's media key unchanged), the public page at
``https://v.delo.sh/<token>/<name>`` is text/html with two cards, every item mp4 decodes end to end
with ``ffmpeg -f null``, ``gallery.json`` parses with two items, and in headless Chromium pressing
``Pick B`` puts B's ``data-msg`` on the clipboard and marks card B picked.

The credentials come from the environment, resolved by ``op run`` from the unit's env file:

  op run --env-file=ops/systemd/artifact-service/artifact-service.env.op -- \\
      ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-gallery-proof.py [--keep]

The proof removes the objects it wrote (everything under its token, and any leftover page of the
same name from an earlier aborted run) and purges their URLs; ``--keep`` leaves them. The evidence
JSON (ids, tokens, states, digests; no secrets, no bytes) goes to
``ops/live/evidence/artifact-service-3-4/gallery-proof.json``.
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
FIXTURE = REPO / "services" / "agent-hooks" / "tests" / "fixtures" / "project.artifact.create.command.gallery.json"
EVIDENCE = Path(__file__).resolve().parent / "evidence" / "artifact-service-3-4" / "gallery-proof.json"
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
NAME = "artifact-service-3-4-proof"
AGENT = "artifact-service-proof/1"  # Cloudflare answers the default urllib agent with error 1010
CHROME = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/131.0.0.0 Safari/537.36")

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


def make_clip(path: Path, pattern: str) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"{pattern}=size=640x360:rate=24:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "mpeg4", "-c:a", "libmp3lame", "-shortest", str(path)],
        check=True,
    )


def build_command(token: str, clips: list[Path], labels: list[str], notes: list[str | None], staging: FileStaging) -> dict:
    env = copy.deepcopy(json.loads(FIXTURE.read_text()))
    cid = str(uuid.uuid4())
    env["id"] = env["command_id"] = env["correlationid"] = cid
    data = env["data"]
    art = data["artifact"]
    art["name"] = NAME
    entries, items = [], []
    for index, clip in enumerate(clips):
        raw = clip.read_bytes()
        digest = staging.add(raw)
        path = f"take-{chr(97 + index)}.mkv"
        entries.append({"path": path, "sha256": digest, "bytes": len(raw), "media_type": "application/octet-stream",
                        "ref": f"sha256:{digest}"})
        item = {"path": path, "label": labels[index]}
        if notes[index]:
            item["notes"] = notes[index]
        items.append(item)
    art["files"] = entries
    art["items"] = items
    art["entry"] = entries[0]["path"]
    art["manifest_sha256"] = contract.project_artifact_manifest_sha256(entries)
    art["video"] = {
        "title": "Story 3.4 proof gallery",
        "description": "Generated by artifact-service-gallery-proof.py.",
        "indexable": False,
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


def decodes(scratch: Path, label: str, url: str) -> tuple[bool, str]:
    status, ctype, body = fetch(url)
    mp4 = scratch / f"{label}.mp4"
    mp4.write_bytes(body)
    decode = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(mp4), "-f", "null", "-"],
                            capture_output=True, text=True)
    streams = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(mp4)],
                             capture_output=True, text=True).stdout.split()
    return status == 200 and decode.returncode == 0 and "h264" in streams, f"{status} {ctype} streams={streams}"


def pick_in_browser(url: str, letter: str) -> tuple[bool, str, str, bool]:
    """Load the page in headless Chromium, press ``Pick <letter>``, read the clipboard back. Returns
    (ok, expected data-msg, clipboard text, card is picked)."""
    from playwright.sync_api import sync_playwright  # lazy: only this check needs a browser

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            context = browser.new_context(user_agent=CHROME, permissions=["clipboard-read", "clipboard-write"])
            context.grant_permissions(["clipboard-read", "clipboard-write"], origin=BASE)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            button = page.locator("button.pick", has_text=f"Pick {letter}")
            expected = button.get_attribute("data-msg") or ""
            button.click()
            # .picked is set before the async clipboard write: poll the clipboard (bounded) until it settles
            clipboard = ""
            for _ in range(50):
                clipboard = page.evaluate("navigator.clipboard.readText()")
                if clipboard == expected:
                    break
                page.wait_for_timeout(200)
            picked = page.locator(f"article.card#{letter.lower()}.picked").count() == 1
        finally:
            browser.close()
    return bool(expected) and clipboard == expected and picked, expected, clipboard, picked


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
    scratch = Path(tempfile.mkdtemp(prefix="gallery-proof-"))
    token = uuid.uuid4().hex[:16]
    try:
        for stale in leftover_tokens(sink):
            remove_token(sink, purger, stale)
            print("note: removed a leftover proof page from an earlier run")

        clip_a, clip_b, clip_b2 = scratch / "a.mkv", scratch / "b.mkv", scratch / "b2.mkv"
        make_clip(clip_a, "testsrc")
        make_clip(clip_b, "smptebars")
        make_clip(clip_b2, "rgbtestsrc")
        staging_dir = scratch / "staging"
        staging_dir.mkdir()
        staging = FileStaging(staging_dir)
        bus = RecordingBus()
        ledger = Ledger(scratch / "state.sqlite3")
        ports = Ports(store=Unused(), verifier=Unused(), bus=bus, policy=ContentPolicy(), staging=staging,
                      video=sink, encoder=VideoEncoder(scratch / "work", runner=SubprocessRunner()),
                      purger=purger, video_check=HttpsVideoCheck())
        pipeline = Pipeline(ledger, ports, video_base=BASE)

        labels, notes = ["Take A", "Take B"], ["The warm one.", None]
        outcomes = []
        keys_after: list[list[str]] = []
        for index, clips in enumerate(([clip_a, clip_b], [clip_a, clip_b2])):
            before = len(bus.replies)
            cmd = build_command(token, clips, labels, notes, staging)
            delivery = Delivery(cmd)
            outcome = pipeline.handle(delivery)
            replies = bus.replies[before:]
            outcomes.append({"command_id": cmd["command_id"], "outcome": outcome.state,
                             "states": [r["data"]["state"] for r in replies], "replies": replies,
                             "acked": delivery.acked, "naks": len(delivery.naks)})
            check(f"publish {index + 1}: accepted then published",
                  outcomes[-1]["states"] == ["accepted", "published"], str(outcomes[-1]["states"]))
            check(f"publish {index + 1}: delivery acked, never naked", delivery.acked == 1 and not delivery.naks)
            for doc in replies:
                validate_envelope(doc)
            keys_after.append(sorted(k.split("/", 1)[1] for k in sink.list_keys(token + "/")))

        first, second = outcomes
        url1 = first["replies"][-1]["data"]["artifact"]["entry_url"]
        url2 = second["replies"][-1]["data"]["artifact"]["entry_url"]
        check("both publishes land at <base>/<token>/<name>", url1 == url2 == f"{BASE}/{token}/{NAME}", url1)
        check("neither publish reports url_changed",
              not any(r["data"].get("url_changed") for o in outcomes for r in o["replies"]))
        facts = bus.facts
        check("two facts, both of kind gallery on r2-video",
              len(facts) == 2 and all(f["data"]["artifact"]["kind"] == "gallery"
                                      and f["data"]["artifact"]["host"] == "r2-video" for f in facts))
        for doc in facts:
            validate_envelope(doc)
        fact = facts[-1] if facts else None
        outputs = sorted(f["path"] for f in fact["data"]["artifact"]["files"]) if fact else []
        first_outputs = sorted(f["path"] for f in facts[0]["data"]["artifact"]["files"]) if facts else []
        check("each fact lists the page, gallery.json and 2 objects per item",
              len(outputs) == 6 and len(first_outputs) == 6 and NAME in outputs and "gallery.json" in outputs,
              f"{len(first_outputs)}/{len(outputs)} files")
        check("R2 keys under the token equal the second fact's files", bool(outputs) and keys_after[1] == outputs,
              f"{len(keys_after[1])} keys")

        def item_keys(keys: list[str], letter: str) -> list[str]:
            return [k for k in keys if re.fullmatch(rf"{NAME}-{letter}-[0-9a-f]{{10}}\.(mp4|jpg)", k)]

        check("A's media key is unchanged by the republish", item_keys(keys_after[0], "a") == item_keys(keys_after[1], "a")
              and len(item_keys(keys_after[1], "a")) == 2)
        old_b, new_b = set(item_keys(keys_after[0], "b")), set(item_keys(keys_after[1], "b"))
        check("the old B keys are gone and new B keys are there", bool(old_b) and bool(new_b) and not (old_b & new_b),
              f"{len(old_b)} old, {len(new_b)} new")
        if fact:
            check("every output sha matches its R2 metadata",
                  all(sink.sha256(f"{token}/{f['path']}") == f["sha256"] for f in fact["data"]["artifact"]["files"]))

        status, ctype, page = fetch(url1)
        html = page.decode("utf-8", "replace")
        cards = len(re.findall(r'<article class="card"', html))
        check("public page is text/html with 2 cards", status == 200 and ctype.startswith("text/html") and cards == 2,
              f"{status} {ctype} cards={cards}")
        check("public page is noindex", 'name="robots" content="noindex"' in html)

        status, ctype, raw = fetch(f"{BASE}/{token}/gallery.json")
        try:
            manifest = json.loads(raw)
        except ValueError:
            manifest = {}
        items = manifest.get("items", [])
        check("gallery.json parses with 2 items in order", status == 200 and [i.get("letter") for i in items] == ["A", "B"]
              and [i.get("label") for i in items] == labels, f"{status} {ctype}")
        check("gallery.json names the republished B", len(items) == 2 and items[1]["video"] in new_b)
        for item in items:
            ok, detail = decodes(scratch, item["letter"], item["video_url"])
            check(f"item {item['letter']} mp4 decodes end to end", ok, detail)

        try:
            ok, expected, clipboard, picked = pick_in_browser(url1, "B")
            check("Pick B copies its message and marks card B picked", ok, f"picked={picked}")
            pick = {"expected": expected, "clipboard": clipboard, "picked": picked}
        except Exception as exc:
            check("Pick B copies its message and marks card B picked", False, f"{type(exc).__name__}: {exc}"[:300])
            pick = {}

        evidence = {
            "story": "3.4",
            "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "name": NAME,
            "base": BASE,
            "token": token,
            "publishes": [{k: v for k, v in o.items() if k != "replies"} for o in outcomes],
            "entry_urls": [url1, url2],
            "keys_after_publish": keys_after,
            "outputs": [{k: f[k] for k in ("path", "sha256", "bytes", "media_type")} for f in fact["data"]["artifact"]["files"]] if fact else [],
            "pick": pick,
            "left_in_place": bool(args.keep),
            "checks": results,
        }
        ledger.close()
        if not args.keep:
            cleaned = remove_token(sink, purger, token)
            check("cleanup removed every proof object", sink.list_keys(token + "/") == [] and bool(cleaned))
        EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE.write_text(json.dumps(evidence, indent=2, default=str) + "\n")
        print(f"evidence {EVIDENCE.relative_to(REPO)}")
        failed = [r for r in results if not r["ok"]]
        print("PASS all checks" if not failed else f"FAIL {len(failed)} check(s)")
        return 1 if failed else 0
    finally:
        if not args.keep:
            try:
                remove_token(sink, purger, token)
            except Exception:
                pass
            shutil.rmtree(scratch, ignore_errors=True)
        else:
            print(f"kept {scratch}")


if __name__ == "__main__":
    raise SystemExit(main())
