#!/usr/bin/env python3
"""Live delete proof for artifact-service (story 5.3): the AD-17 delete pair through the real clients.

Run it with the service unit running the story 5.3 code (durable with `filter_subjects`, real MinIO,
R2, Cloudflare purge, NATS) and, for step 4, the vault projector. It drives the shipped clients
(skillex `publish.py --delete`, `video.py --delete`) and only observes the rest:

  ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-delete-proof.py \\
      [--tag delete-<stamp>] [--timeout 120] [--no-vault] [--no-video]

Steps (a core NATS subscription to both reply subjects and both facts is open for the whole run):

  1  page      -> a unique page through `publish.py` is `published` and its URL answers 200;
                  `publish.py --delete` answers `deleted` (objects_deleted > 0); the reply is on the delete
                  reply subject; the `deleted` fact is on BLOODBANK_EVENTS with `causationid` = command_id,
                  one fact only, and no URL, token or path in it; the URL answers 404; a second delete
                  answers `absent` (exit 1) and emits no fact
  2  republish -> the SAME bytes published again answer `published` (never `duplicate`); then a cleanup delete
                  answers `deleted` and the URL is 404 again
  3  video     -> a 1 s clip through `video.py` is `published`, its page and media URLs answer 200;
                  `video.py --delete NAME` answers `deleted`; the page and media URLs answer 404 (the Cloudflare
                  edge was purged); a second delete is `absent`
  4  vault     -> the vault copy and the pointer note of the step-1 page are still on disk after the delete
                  (the vault sink never deletes); skipped with --no-vault

It prints ids, states, HTTP codes and counts only: never a token, a body or a credential. The evidence JSON
goes to ops/live/evidence/artifact-service-5-3/delete-proof.json. Exit 1 when any check fails. Needs nats-py
(the mise python has it), ffmpeg (step 3), and the skillex checkout's scripts.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

import nats

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_ledger import ProbeLedger  # noqa: E402  (DW-38: the proof removes what it published)

LEDGER = ProbeLedger(at_exit=True)
EVIDENCE = Path(__file__).resolve().parent / "evidence" / "artifact-service-5-3" / "delete-proof.json"
SCRIPTS = Path(os.environ.get("ARTIFACTS_SCRIPTS", str(Path.home() / ".agents" / "skills" / "artifacts" / "scripts")))
CREATE_REPLY = "bloodbank.rpy.project.artifact.create"
DELETE_REPLY = "bloodbank.rpy.project.artifact.delete"
PUBLISHED_FACT = "bloodbank.evt.project.artifact.published"
DELETED_FACT = "bloodbank.evt.project.artifact.deleted"
EVENTS_STREAM = "BLOODBANK_EVENTS"
AGENT = "artifact-service-proof/1"  # Cloudflare answers the default urllib agent with error 1010
URLISH = re.compile(r"https?://|s3://|s3\.delo\.sh|v\.delo\.sh|entry_url|share_token\b", re.I)


def get_status(url: str) -> int:
    """The status of an anonymous GET (0 when unreachable)."""
    request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            response.read()
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, OSError):
        return 0


def get_body(url: str) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (urllib.error.URLError, OSError):
        return 0, b""


def split_receipt(stdout: str) -> tuple[dict, str]:
    """(receipt, last line) of a client's stdout: indented JSON, then the URL when there is one."""
    text = stdout.strip()
    if text.endswith("}"):
        return json.loads(text), ""
    head, _, last = text.rpartition("\n")
    return json.loads(head), last


class Proof:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.checks: list[dict] = []
        self.steps: dict = {}
        self.replies: list[dict] = []
        self.facts: list[dict] = []
        self.started = time.time()
        self.nonce = uuid.uuid4().hex
        self.page_name = f"{args.tag}-page"
        self.video_name = f"{args.tag}-clip"
        self.day = datetime.now().strftime("%Y-%m-%d")
        self.scratch = Path(tempfile.mkdtemp(prefix="delete-proof-"))
        self.spool = self.scratch / "command-spool"
        self.cleanup: list[list[str]] = []

    def check(self, label: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"check": label, "ok": bool(ok), "detail": detail})
        print(f"{'ok  ' if ok else 'FAIL'} {label}" + (f" ({detail})" if detail else ""))
        return bool(ok)

    # ------------------------------------------------------------------ plumbing

    def client(self, script: str, *argv: str, timeout: float = 1900) -> subprocess.CompletedProcess:
        env = {**os.environ, "ARTIFACTS_COMMAND_SPOOL": str(self.spool)}
        return subprocess.run([sys.executable, str(SCRIPTS / script), *argv], capture_output=True, text=True,
                              timeout=timeout, env=env, cwd=str(REPO))

    def page_file(self) -> Path:
        path = self.scratch / "src" / "index.html"
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"<!doctype html><meta charset=utf-8><title>Delete proof</title>"
                        f"<p>story 5.3 {self.nonce}</p>\n", encoding="utf-8")
        return path

    def publish_page(self) -> subprocess.CompletedProcess:
        return self.client("publish.py", str(self.page_file()), "--name", self.page_name,
                           "--project", self.args.project, "--date", self.day)

    def delete_page(self) -> subprocess.CompletedProcess:
        return self.client("publish.py", "--delete", self.page_name, "--project", self.args.project,
                           "--date", self.day)

    def replies_for(self, cid: str) -> list[dict]:
        return [r for r in self.replies if r.get("causationid") == cid]

    def facts_for(self, cid: str, subject: str) -> list[dict]:
        return [f for f in self.facts if f.get("causationid") == cid and f.get("subject") == subject]

    async def wait_for(self, predicate, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.5)
        return predicate()

    async def stream_has(self, js, subject: str, cid: str) -> dict | None:
        """The last message on `subject` in BLOODBANK_EVENTS when it was caused by `cid` (retries a few seconds)."""
        for _ in range(20):
            try:
                msg = await js.get_last_msg(EVENTS_STREAM, subject)
                doc = json.loads(msg.data)
                if doc.get("causationid") == cid:
                    return doc
            except Exception:  # noqa: BLE001 (nothing on the subject yet)
                pass
            await asyncio.sleep(0.5)
        return None

    # ------------------------------------------------------------------ steps

    async def step_page(self, js) -> None:
        print("1: a unique page, published, deleted by command, gone")
        out = await asyncio.to_thread(self.publish_page)
        self.check("1: publish.py exits 0", out.returncode == 0, "" if out.returncode == 0 else out.stderr.strip()[-200:])
        if out.returncode != 0:
            return
        receipt, url = split_receipt(out.stdout)
        self.cleanup.append(["publish.py", "--delete", self.page_name, "--project", self.args.project,
                             "--date", self.day])
        self.check("1: state published", receipt.get("state") == "published", str(receipt.get("state")))
        self.check("1: the URL answers 200", get_status(url) == 200, str(get_status(url)))
        self.steps["page"] = {"name": self.page_name, "create_command_id": receipt.get("command_id"),
                              "create_state": receipt.get("state")}
        self.page_url = url

        out = await asyncio.to_thread(self.delete_page)
        self.check("1: publish.py --delete exits 0", out.returncode == 0, "" if out.returncode == 0 else out.stderr.strip()[-200:])
        if out.returncode != 0:
            return
        deleted, _ = split_receipt(out.stdout)
        cid = deleted["command_id"]
        self.check("1: delete state deleted", deleted.get("state") == "deleted", str(deleted.get("state")))
        self.check("1: the receipt names the page and counts its objects",
                   deleted.get("name") == self.page_name and (deleted.get("objects_deleted") or 0) > 0,
                   str(deleted.get("objects_deleted")))
        await self.wait_for(lambda: len(self.facts_for(cid, DELETED_FACT)) >= 1, self.args.timeout)
        await asyncio.sleep(2)
        replies = self.replies_for(cid)
        self.check("1: one reply on the delete reply subject, state deleted",
                   len(replies) == 1 and replies[0]["subject"] == DELETE_REPLY
                   and replies[0]["data"]["state"] == "deleted",
                   str([(r["subject"].rsplit(".", 1)[-1], r["data"]["state"]) for r in replies]))
        facts = self.facts_for(cid, DELETED_FACT)
        self.check("1: exactly one deleted fact on the wire for the command_id", len(facts) == 1, str(len(facts)))
        stored = await self.stream_has(js, DELETED_FACT, cid)
        self.check("1: the fact is stored on BLOODBANK_EVENTS with causationid = command_id", stored is not None)
        if stored:
            art = stored["data"]["artifact"]
            self.check("1: the fact names the location's artifact and the object count",
                       art.get("name") == self.page_name and art.get("host") == "minio-projects"
                       and art.get("objects_deleted") == deleted.get("objects_deleted"))
            self.check("1: the fact carries no URL, token or path", not URLISH.search(json.dumps(stored)))
            self.check("1: the reply event_ids name the fact", replies and replies[0]["data"].get("event_ids")
                       == [stored["id"]])
        self.check("1: no `published` fact was emitted for the delete", not self.facts_for(cid, PUBLISHED_FACT))
        status = get_status(self.page_url)
        self.check("1: the URL answers 404", status == 404, str(status))
        self.steps["page"].update(delete_command_id=cid, delete_state=deleted.get("state"),
                                  objects_deleted=deleted.get("objects_deleted"),
                                  fact_id=(stored or {}).get("id"), url_after_delete=status)

        out = await asyncio.to_thread(self.delete_page)
        self.check("1: a second delete exits 1 with state absent", out.returncode == 1 and '"absent"' in out.stderr,
                   f"rc={out.returncode}")
        absent = json.loads(out.stderr.strip().splitlines()[-1]) if out.stderr.strip() else {}
        await asyncio.sleep(3)
        self.check("1: absent emits no fact", not self.facts_for(absent.get("command_id", ""), DELETED_FACT))
        self.steps["page"]["second_delete_state"] = absent.get("state")

    async def step_republish(self) -> None:
        print("2: the same bytes after a delete are applied, not duplicate")
        out = await asyncio.to_thread(self.publish_page)
        self.check("2: publish.py exits 0", out.returncode == 0, "" if out.returncode == 0 else out.stderr.strip()[-200:])
        if out.returncode != 0:
            return
        receipt, url = split_receipt(out.stdout)
        self.check("2: the same bytes answer published (never duplicate)", receipt.get("state") == "published",
                   str(receipt.get("state")))
        self.check("2: the URL answers 200 again", get_status(url) == 200)
        out = await asyncio.to_thread(self.delete_page)
        deleted, _ = split_receipt(out.stdout) if out.returncode == 0 else ({}, "")
        self.check("2: the cleanup delete answers deleted", deleted.get("state") == "deleted", str(deleted.get("state")))
        status = get_status(url)
        self.check("2: the URL answers 404 again", status == 404, str(status))
        self.steps["republish"] = {"create_state": receipt.get("state"), "delete_state": deleted.get("state"),
                                   "url_after_delete": status}

    def make_clip(self) -> Path:
        path = self.scratch / "clip.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc=size=320x180:rate=24:duration=1", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)], check=True)
        return path

    async def step_video(self, js) -> None:
        print("3: a 1 s clip through video.py, deleted by command, edge purged")
        if not shutil.which("ffmpeg"):
            self.check("3: ffmpeg is installed", False)
            return
        clip = await asyncio.to_thread(self.make_clip)
        out = await asyncio.to_thread(self.client, "video.py", str(clip), "--name", self.video_name,
                                      "--title", "Delete proof clip", "--project", self.args.project)
        self.check("3: video.py exits 0", out.returncode == 0, "" if out.returncode == 0 else out.stderr.strip()[-200:])
        if out.returncode != 0:
            return
        receipt, url = split_receipt(out.stdout)
        self.cleanup.append(["video.py", "--delete", self.video_name, "--project", self.args.project])
        self.check("3: state published", receipt.get("state") == "published", str(receipt.get("state")))
        status, page = await asyncio.to_thread(get_body, url)
        self.check("3: the page URL answers 200", status == 200, str(status))
        src = re.search(rb'<source src="([^"]+)"', page)
        media = urllib.parse.urljoin(url, src.group(1).decode()) if src else None
        self.check("3: the page has a media URL that answers 200", bool(media) and get_status(media) == 200)

        out = await asyncio.to_thread(self.client, "video.py", "--delete", self.video_name,
                                      "--project", self.args.project)
        self.check("3: video.py --delete exits 0", out.returncode == 0, "" if out.returncode == 0 else out.stderr.strip()[-200:])
        if out.returncode != 0:
            return
        deleted, _ = split_receipt(out.stdout)
        cid = deleted["command_id"]
        self.check("3: delete state deleted with objects counted",
                   deleted.get("state") == "deleted" and (deleted.get("objects_deleted") or 0) > 0,
                   f"{deleted.get('state')} {deleted.get('objects_deleted')}")
        await self.wait_for(lambda: len(self.facts_for(cid, DELETED_FACT)) >= 1, self.args.timeout)
        stored = await self.stream_has(js, DELETED_FACT, cid)
        self.check("3: the fact is on BLOODBANK_EVENTS with causationid = command_id", stored is not None)
        if stored:
            self.check("3: the fact is r2-video and carries no URL or token",
                       stored["data"]["artifact"].get("host") == "r2-video" and not URLISH.search(json.dumps(stored)))
        page_status = get_status(url)
        media_status = get_status(media) if media else -1
        self.check("3: the page URL answers 404", page_status == 404, str(page_status))
        self.check("3: the media URL answers 404 (edge purged)", media_status == 404, str(media_status))
        out = await asyncio.to_thread(self.client, "video.py", "--delete", self.video_name,
                                      "--project", self.args.project)
        second = json.loads(out.stderr.strip().splitlines()[-1]) if out.stderr.strip() else {}
        self.check("3: a second delete exits 1 with state absent", out.returncode == 1 and second.get("state") == "absent",
                   f"rc={out.returncode}")
        self.steps["video"] = {"name": self.video_name, "create_state": receipt.get("state"),
                               "delete_command_id": cid, "delete_state": deleted.get("state"),
                               "objects_deleted": deleted.get("objects_deleted"),
                               "page_after_delete": page_status, "media_after_delete": media_status,
                               "second_delete_state": second.get("state"),
                               "fact_id": (stored or {}).get("id")}

    def project_dir(self) -> Path | None:
        mapping = json.loads(Path(self.args.mapping).read_text())
        target = mapping.get(self.args.project)
        return Path(self.args.vault_root) / target if target else None

    async def step_vault(self) -> None:
        print("4: the vault copy and the pointer note of the step-1 page are still on disk")
        base = self.project_dir()
        if not self.check("4: the project has a vault mapping", base is not None and base.is_dir()):
            return
        found: list[Path] = []

        def look() -> bool:
            found[:] = sorted(base.glob(f"*/{self.page_name}.md"))
            return bool(found)

        await self.wait_for(look, self.args.timeout)
        if not self.check("4: the pointer note exists after the delete", bool(found)):
            return
        folder = found[0].parent / self.page_name
        written = [p for p in folder.rglob("*") if p.is_file()] if folder.is_dir() else []
        self.check("4: the vault folder and its files exist after the delete", bool(written), str(len(written)))
        self.steps["vault"] = {"note": str(found[0].relative_to(Path(self.args.vault_root))), "files": len(written)}

    # ------------------------------------------------------------------ run

    async def main(self) -> int:
        print(f"delete proof tag={self.args.tag} project={self.args.project}")
        LEDGER.page(self.page_name, project=self.args.project, date=self.day)
        LEDGER.video(self.video_name, project=self.args.project)
        active = subprocess.run(["systemctl", "--user", "is-active", "bloodbank-artifact-service"],
                                capture_output=True, text=True)
        if active.stdout.strip() != "active":
            print("FAIL bloodbank-artifact-service is not active")
            return 1
        if not (SCRIPTS / "publish.py").is_file():
            print(f"FAIL the skillex scripts are not at {SCRIPTS}")
            return 1
        nc = await nats.connect(self.args.nats_url, name="artifact-service-delete-proof", connect_timeout=5)
        js = nc.jetstream()
        try:
            async def on_reply(msg) -> None:
                self.replies.append(json.loads(msg.data))

            async def on_fact(msg) -> None:
                doc = json.loads(msg.data)
                doc["subject"] = msg.subject
                self.facts.append(doc)

            for subject in (CREATE_REPLY, DELETE_REPLY):
                await nc.subscribe(subject, cb=on_reply)
            for subject in (PUBLISHED_FACT, DELETED_FACT):
                await nc.subscribe(subject, cb=on_fact)
            await nc.flush()
            await self.step_page(js)
            await self.step_republish()
            if self.args.no_video:
                print("3: skipped (--no-video)")
            else:
                await self.step_video(js)
            if self.args.no_vault:
                print("4: skipped (--no-vault)")
            else:
                await self.step_vault()
        finally:
            await nc.close()
            await asyncio.to_thread(self.cleanup_leftovers)
        # DW-38: the vault copy and pointer notes step 4 proved are kept by the sink go through the operator verb
        cleanup = await asyncio.to_thread(LEDGER.sweep)
        self.check("cleanup: the vault copies are retired through the projector verb (the sink itself never deletes)", LEDGER.all_clean())
        failed = [c["check"] for c in self.checks if not c["ok"]]
        EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE.write_text(json.dumps({
            "story": "5.3", "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tag": self.args.tag, "project": self.args.project, "steps": self.steps, "checks": self.checks,
            "cleanup": cleanup,
        }, indent=2, default=str) + "\n")
        print(f"evidence {EVIDENCE.relative_to(REPO)}")
        print(f"\n{len(self.checks) - len(failed)}/{len(self.checks)} checks ok")
        for label in failed:
            print(f"FAILED: {label}")
        shutil.rmtree(self.scratch, ignore_errors=True)
        return 0 if not failed else 1

    def cleanup_leftovers(self) -> None:
        """Best effort: a run that stopped early still removes what it published (a delete of an absent page is harmless)."""
        for argv in self.cleanup:
            try:
                self.client(*argv, timeout=300)
            except Exception:  # noqa: BLE001
                pass


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tag", default=datetime.now().strftime("delete-proof-%Y%m%d%H%M%S"),
                    help="prefix of the artifact names this run publishes")
    ap.add_argument("--project", default="bloodbank")
    ap.add_argument("--nats-url", default="nats://127.0.0.1:4222")
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--no-vault", action="store_true", help="skip step 4 (the projector unit is not running)")
    ap.add_argument("--no-video", action="store_true", help="skip step 3 (no ffmpeg or R2)")
    ap.add_argument("--vault-root", default=os.environ.get("ARTIFACT_VAULT_ROOT", str(Path.home() / "code" / "DeLoDocs")))
    ap.add_argument("--mapping", default=os.environ.get(
        "ARTIFACT_VAULT_MAPPING", str(Path.home() / ".config" / "bloodbank" / "artifact-vault-mapping.json")))
    args = ap.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", args.tag):
        ap.error("--tag must be lowercase letters, digits and hyphens")
    return asyncio.run(Proof(args).main())


if __name__ == "__main__":
    raise SystemExit(main())
