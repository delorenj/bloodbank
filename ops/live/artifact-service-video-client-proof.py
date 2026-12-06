#!/usr/bin/env python3
"""Live proof for artifact-service story 3.5: video.py as a thin client of the running service.

Makes a 2 s generated clip and runs the skillex client exactly as an agent would:

  python3 <skill>/scripts/video.py clip.mp4 --name artifact-service-3-5-proof --project bloodbank

against the live bloodbank-artifact-service on this machine (NATS, the artifact-staging bucket, R2
and the Cloudflare purge are all the real ones). It asserts:

  * the client exits 0 with `state: published` and `ok: true` (the clip carries a per-run tag, so
    every run is new bytes: the service probes, encodes, uploads and purges for real, never a duplicate);
  * the last stdout line is the URL and equals the receipt's `entry_url` (the service's final URL);
  * stderr showed the URL before the wait;
  * the public page is text/html with a <video> element and an mp4 <source>;
  * the mp4 the page names is served and decodes end to end with `ffmpeg -f null`;
  * (when Playwright and a Chromium are installed) the player really plays: `video.play()` resolves
    and `currentTime` moves. Skipped with a note otherwise.

The R2 objects stay (one name, one URL: a rerun republishes the same page). The evidence JSON (url,
state, ids, digests, timings; no secrets, no bytes) goes to
``ops/live/evidence/artifact-service-3-5/video-client-proof.json``.

  python3 ops/live/artifact-service-video-client-proof.py [--skill-dir DIR]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

EVIDENCE = Path(__file__).resolve().parent / "evidence" / "artifact-service-3-5" / "video-client-proof.json"
NAME = "artifact-service-3-5-proof"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
AGENT = "artifact-service-proof/1"  # Cloudflare answers the default urllib agent with error 1010
DEFAULT_SKILL = Path.home() / "code" / "skillex" / "all-skills" / "artifacts"

checks: list[tuple[str, bool, str]] = []


def check(label: str, ok: bool, detail: str = "") -> bool:
    checks.append((label, ok, detail))
    print(("PASS " if ok else "FAIL ") + label + (f" ({detail})" if detail and not ok else ""))
    return ok


def make_clip(path: Path, tag: str) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=24:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "mpeg4", "-c:a", "libmp3lame", "-shortest",
         "-metadata", f"comment={tag}", str(path)],
        check=True,
    )


def fetch(url: str) -> tuple[int, str, bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=120) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, "", b""


def decode_all(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "null", "-"],
                          capture_output=True, text=True)


def play_in_chromium(page_url: str) -> dict:
    """Skipped only when Playwright or a Chromium is missing; a page that will not play is an error."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"skipped": "playwright is not installed"}
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        except Exception as exc:  # no Chromium installed, sandbox refusal, ...
            return {"skipped": f"chromium could not run: {str(exc).splitlines()[0][:160]}"}
        try:
            page = browser.new_page(user_agent=AGENT)
            page.goto(page_url, wait_until="load", timeout=60000)
            page.wait_for_selector("video", timeout=30000)
            return page.evaluate(
                """async () => {
                    const v = document.querySelector('video');
                    v.muted = true;
                    await v.play();
                    await new Promise(r => setTimeout(r, 1200));
                    return {currentTime: v.currentTime, duration: v.duration, error: v.error ? v.error.code : null};
                }""")
        except Exception as exc:  # the page would not load or play: that fails the check
            return {"error": str(exc).splitlines()[0][:200]}
        finally:
            browser.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--skill-dir", default=str(DEFAULT_SKILL), help="the artifacts skill checkout (default: skillex all-skills/artifacts)")
    args = ap.parse_args()
    video_py = Path(args.skill_dir) / "scripts" / "video.py"
    if not video_py.is_file():
        print(f"FAIL no video.py at {video_py}")
        return 1
    if not (shutil.which("ffmpeg") and shutil.which("mc")):
        print("FAIL ffmpeg and mc must be installed")
        return 1

    LEDGER.video(NAME, project="bloodbank")
    scratch = Path(tempfile.mkdtemp(prefix="video-client-proof-"))
    evidence: dict = {"story": "3.5", "name": NAME, "ran_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        clip = scratch / "clip.mp4"
        evidence["clip_tag"] = tag = uuid.uuid4().hex
        make_clip(clip, tag)
        evidence["source_sha256"] = hashlib.sha256(clip.read_bytes()).hexdigest()
        env = dict(os.environ, ARTIFACTS_COMMAND_SPOOL=str(scratch / "spool"))
        started = time.time()
        run = subprocess.run([sys.executable, str(video_py), str(clip), "--name", NAME, "--project", "bloodbank",
                              "--title", "artifact-service 3.5 proof"],
                             env=env, capture_output=True, text=True, timeout=2000, cwd=str(scratch))
        evidence["client_seconds"] = round(time.time() - started, 1)
        evidence["client_exit"] = run.returncode
        if not check("the client exits 0", run.returncode == 0, run.stderr.strip()[-400:]):
            return finish(evidence)
        lines = run.stdout.rstrip("\n").split("\n")
        url = lines[-1]
        try:
            receipt = json.loads("\n".join(lines[:-1]))
        except ValueError:
            check("stdout is the receipt JSON then the URL", False, run.stdout[-300:])
            return finish(evidence)
        evidence["receipt"] = {k: receipt.get(k) for k in (
            "ok", "state", "name", "share_token", "token_source", "entry_url", "command_id", "idempotency_key",
            "event_ids", "url_changed", "requested_url", "staged")}
        check("receipt ok with state published (new bytes: a real encode and upload)",
              receipt.get("ok") is True and receipt.get("state") == "published",
              json.dumps(receipt)[:300])
        check("the last stdout line is the receipt's entry_url", url == receipt.get("entry_url"), f"{url!r} vs {receipt.get('entry_url')!r}")
        check("the URL has the v.delo.sh shape", bool(re.fullmatch(r"https://v\.delo\.sh/[0-9a-f]{16}/" + NAME, url)), url)
        first = receipt.get("requested_url") or url  # the URL printed before the wait
        check("stderr showed the URL before the wait", f"artifacts: publishing {first} through artifact-service" in run.stderr,
              run.stderr[-300:])
        check("the command carried one staged source", receipt.get("staged") == 1, str(receipt.get("staged")))
        evidence["entry_url"] = url

        status, ctype, body = fetch(url)
        page = body.decode("utf-8", "replace")
        check("the page is 200 text/html", status == 200 and ctype.startswith("text/html"), f"{status} {ctype}")
        has_video = "<video" in page
        source = re.search(r"<source[^>]+src=[\"']([^\"']+\.mp4)[\"']", page) or re.search(r"<video[^>]+src=[\"']([^\"']+\.mp4)[\"']", page)
        check("the page has a <video> element with an mp4 source", has_video and bool(source), page[:200])
        if not (has_video and source):
            return finish(evidence)
        media_url = urllib.parse.urljoin(url, source.group(1))
        evidence["media_url"] = media_url
        status, ctype, media = fetch(media_url)
        check("the mp4 is served", status == 200 and len(media) > 1000 and ctype.startswith(("video/", "application/octet")), f"{status} {ctype} {len(media)}")
        out = scratch / "served.mp4"
        out.write_bytes(media)
        evidence["media_bytes"] = len(media)
        evidence["media_sha256"] = hashlib.sha256(media).hexdigest()
        decoded = decode_all(out)
        check("the mp4 decodes end to end with ffmpeg", decoded.returncode == 0 and not decoded.stderr.strip(), decoded.stderr.strip()[-300:])

        played = play_in_chromium(url)
        evidence["playback"] = played
        if "skipped" in played:
            print(f"note: browser playback skipped: {played['skipped']}")
        else:
            check("the player plays in Chromium (currentTime moves)", (played.get("currentTime") or 0) > 0 and not played.get("error"), json.dumps(played))
        return finish(evidence)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def finish(evidence: dict) -> int:
    evidence["cleanup"] = LEDGER.sweep()
    ok = all(c[1] for c in checks)
    evidence["checks"] = [{"label": label, "ok": passed} for label, passed, _ in checks]
    evidence["ok"] = ok
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    print("PASS all checks" if ok else "FAIL some checks failed")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
