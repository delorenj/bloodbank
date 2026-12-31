"""artifact-vault-projector: copies published artifacts into the project vault.

A SEPARATE bus consumer from the sidecar (no direct calls, no shared
process) with TWO inputs, one JetStream durable each, in one process sharing
one state DB and one VaultWriter:

  created    bloodbank.evt.project.artifact.created (the sidecar's local
             store; retires in story 5.2)
  published  bloodbank.evt.project.artifact.published (the fact, AD-16): for
             host minio-projects every manifest file is read by anonymous
             https GET, length+sha256 checked against the fact BEFORE anything
             of it is written, and lands at
             <mapped project dir>/<url_date>/<name>/<path>. The fetch runs in a
             worker thread; every sqlite and vault touch stays on the loop
             thread. Every accepted fact also gets a `<name>.md` pointer note beside
             its folder; pointer-only facts (r2-video, minio-share, over
             64 MiB, a null sha256) get only the note (never fetched, one row
             whose vault_path is the note). The note is built from an
             allowlist of fact fields: no share token or share URL, ever.
             A sha/length mismatch or a gone object is a durable
             `fetch-mismatch` hold; a transient failure naks; an unsafe path
             segment (or a control character) is an `unsafe-path` deadletter.
             A HIDDEN file (leading `.`: `.memlog.md`) or an over-long name is
             skipped on its own: the rest of the fact and its note land, and
             the note names what stayed at the link. When a file and a folder
             of one name meet across the two inputs, the later writer takes
             the deterministic `-<sha8>` sibling. A second artifact with the
             same name on the same day gets a `<name>-<id8>` sibling folder.
             A republish replaces the files this sink wrote in place (the
             state records each file's sha256) when nobody touched them, drops
             files the new manifest dropped, and keeps a `-<sha8>` sibling
             only for a file a human edited.

Created input: it validates the FULL canonical schema +
invariants before any write, reads the bytes from the sidecar's
content-addressed store (read-only, digest-verified, size-bounded), and
writes them under the operator's configured canonical vault project path:

    <vault-root>/<mapped project dir>/<YYYY-MM-DD>/<title>

Safety contract (every point is tested):

  - Malformed envelopes are rejected by the canonical full schema +
    invariants (core.validate.validate_envelope) BEFORE any store read or
    file write; they are dead-lettered (durable row + explicit CLI), not
    acked-and-lost and not retried forever.
  - Unmapped slugs are durable holds. The resolver maps one to its folder
    (an exact folder-name match first, then evidence + Jev); one it cannot
    place lands in `<$default or Inbox/Artifacts>/<slug>` (recorded as a
    resolution; `--move-folder` carries it later). Never a guessed shadow
    directory under Projects/.
  - A mapped project dir that does not exist (vault reorganised) is a
    durable `missing-target` hold, never recreated: the projector only
    creates date folders below an existing project dir. Restore the dir or
    remap, then `--hold-retry`. `--status` exits nonzero while any mapped
    dir is missing.
  - VaultWriter traverses project/date components through directory fds with
    O_NOFOLLOW — a symlink planted anywhere below the root is refused, not
    followed; nothing can redirect a write outside the root at any race.
  - Files land via O_EXCL tmp + fsync + atomic NO-CLOBBER hard link: a
    competing writer (human or process) can never be overwritten. A
    conflicting existing file gets a deterministic content-addressed suffix
    `-<sha8>` (same bytes always the same name, so replay after a crash
    finds the identical file instead of duplicating); the ACTUAL chosen path
    is what gets recorded in the projection state and returned.
  - Crash between file write and DB record: the deterministic suffix means
    the replay re-derives the same target, sees identical bytes, and records
    it — no duplicate file.
  - Source AND render lengths/digests are validated before either write;
    a missing render blob is a retryable error (never marked projected);
    the render file extension comes from its own media type, not the
    source's.
  - The date folder comes from origin.created_at (the SOURCE event's time,
    not publication time) converted to the configured timezone.
  - No loop: the projector publishes nothing, so it cannot re-enter the
    sidecar.

Usage:
  python3 main.py               # run the consumer loop
  python3 main.py --status      # projection state snapshot (nonzero on unresolved)
  python3 main.py --plan        # show mapping + rules without consuming
  python3 main.py --holds       # list unmapped/malformed dead-letter holds
  python3 main.py --hold-resolve-map <slug> <vault-dir>
      # record an explicit mapping for a held unmapped slug (writes the
      # mapping file) and project the slug's held envelopes
  python3 main.py --hold-retry  # re-project held facts whose cause is gone (dir back,
                                # object republished, unsafe-path under the current rules)
  python3 main.py --move-folder SRC DST [--no-remap] [--no-relink]
      # move/merge a vault folder, remap its slugs (--no-remap: this batch only)
  python3 main.py --adopt-ownership [--split] [--apply] [--facts-file PATH]
      # DW-37: files projected before ownership rows existed get their rows from the recorded facts' shas
      # (a file equal to none of its artifact's revisions is a hand edit and is left alone); a -<sha8> sibling
      # holding the current bytes replaces the stale primary; --split divides a folder two artifacts share.
      # Dry run unless --apply; see adopt.py.
  # --hold-resolve-map, --resolve --apply and --hold-retry spend the same
  # --max-files/--max-bytes/--rate budget as --backfill; the rest stays held.
  python3 main.py --backfill    # dry run: counts of the recorded published facts
                                # that never reached the vault; writes nothing
  python3 main.py --backfill --apply [--max-files N] [--max-bytes N] [--rate F]
      # project them through the sink's own handle() path (newest fact per
      # artifact_id; projected or held facts are skipped, so a re-run after
      # completion processes 0). --facts-file PATH reads a JSONL file instead
      # of Candystore. Holds it creates go through --resolve / --hold-retry.

Environment:
  ARTIFACT_VAULT_NATS_URL     default nats://127.0.0.1:4222
  ARTIFACT_VAULT_STATE_DB     default ~/.local/state/artifact-vault-projector/state.sqlite3
  ARTIFACT_VAULT_MAPPING      required for live runs: explicit JSON mapping file
  ARTIFACT_VAULT_STORE        the sidecar's content store (read-only use)
  ARTIFACT_VAULT_TZ           default America/New_York
  ARTIFACT_VAULT_DURABLE      default bloodbank-artifact-vault-projector
  ARTIFACT_VAULT_BACKFILL     "1" => new durables created with DeliverPolicy.ALL
  ARTIFACT_VAULT_INPUTS       default created,published (comma list)
  ARTIFACT_VAULT_PUBLISHED_DURABLE  default bloodbank-artifact-vault-published
  ARTIFACT_VAULT_PROJECTS_BASE_URL  default https://s3.delo.sh/projects
  ARTIFACT_VAULT_FETCH_TIMEOUT_S    default 30
  ARTIFACT_VAULT_PRIVATE_S3_ACCESS_KEY / _SECRET_KEY / _ENDPOINT
                              the projector's OWN read-only credential for the
                              private host (minio-private, bucket artifact-private,
                              policy artifact-vault-projector-private-ro; endpoint
                              default https://s3.delo.sh). Resolved by `op run` from
                              op://DeLoSecrets refs. Without it a private fact is
                              retried (transient), never written and never held.
  ARTIFACT_VAULT_FACTS_PSQL         --backfill only: psql command prefix reading
                                    Candystore (default: docker exec -i
                                    candystore-postgres psql -U candystore -d candystore)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import re
import signal
import sqlite3
import stat as stat_module
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol
from zoneinfo import ZoneInfo

_HERE = Path(__file__).resolve().parent
_SIDECAR_DIR = _HERE.parent / "artifact-sidecar"
for _p in (str(_HERE), str(_SIDECAR_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import nats
import nats.js.errors
from nats.aio.msg import Msg
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy

from artifact_lib import (
    ARTIFACT_TYPE,
    MAX_CAPTURE_BYTES,
    StoreError,
    get_blob,
    sha256_bytes,
)
from sidecar import SidecarState  # state-db conventions shared for perms
import adopt as adopt_mod
import retire as retire_mod
import backfill as backfill_mod
import fact_history
import resolver
import vault_moves

sys.path.insert(0, str(_HERE.parents[1] / "agent-hooks"))
from core.validate import ContractViolation, _SHARE_URL_RE, validate_envelope  # type: ignore[import-not-found] # noqa: E402

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s [artifact-vault-projector] %(levelname)s %(message)s",
)
log = logging.getLogger("artifact-vault-projector")

EVENTS_STREAM = "BLOODBANK_EVENTS"
PROJECTOR_SUBJECT = "bloodbank.evt.project.artifact.created"
PUBLISHED_SUBJECT = "bloodbank.evt.project.artifact.published"
PUBLISHED_TYPE = "bloodbank.project.artifact.published"
DEFAULT_PUBLISHED_DURABLE = "bloodbank-artifact-vault-published"
DEFAULT_PROJECTS_BASE_URL = "https://s3.delo.sh/projects"
DEFAULT_FETCH_TIMEOUT_S = 30.0
ALL_INPUTS = ("created", "published")
MAX_DELIVER = 10  # consumer max_deliver for both durables; the last published delivery records a retry-exhausted hold
# Above this a fact is a pointer note only (story 4.2), never fetched.
MAX_FETCH_BYTES_TOTAL = 64 * 1024 * 1024
# Hosts whose entry_url is a public link a note may carry. Anything else (the
# share bucket, the private bucket) gets a note with no link: an unknown
# host defaults to no URL.
PUBLIC_HOSTS = ("minio-projects", "r2-video")
# The private host (story 5.1): bucket artifact-private has no anonymous grant, so its files are
# read with the projector's own read-only credential through a locator, never a URL.
PRIVATE_HOST = "minio-private"
PRIVATE_BUCKET = "artifact-private"
PRIVATE_SCHEME = "s3://"
PRIVATE_ACCESS_KEY_ENV = "ARTIFACT_VAULT_PRIVATE_S3_ACCESS_KEY"
PRIVATE_SECRET_KEY_ENV = "ARTIFACT_VAULT_PRIVATE_S3_SECRET_KEY"
PRIVATE_ENDPOINT_ENV = "ARTIFACT_VAULT_PRIVATE_S3_ENDPOINT"
DEFAULT_PRIVATE_ENDPOINT = "https://s3.delo.sh"
_MAX_SEGMENT_BYTES = 200  # UTF-8 bytes: room for a -<sha8> sibling inside a 255-BYTE filesystem name limit

_SCHEMA = """
CREATE TABLE IF NOT EXISTS projections (
    event_id TEXT PRIMARY KEY,
    artifact_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    project_slug TEXT NOT NULL,
    vault_path TEXT NOT NULL,
    projected_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS holds (
    hold_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    event_id TEXT NOT NULL,
    envelope_json TEXT NOT NULL,
    held_at TEXT NOT NULL,
    resolution TEXT
);
CREATE INDEX IF NOT EXISTS idx_holds_unresolved ON holds(resolution) WHERE resolution IS NULL;
CREATE TABLE IF NOT EXISTS resolutions (
    slug TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    hold_kind TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    confidence REAL,
    decider TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    applied INTEGER NOT NULL DEFAULT 0,
    outcome_json TEXT,
    decision_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resolutions_slug ON resolutions(slug, decided_at);
-- Every file the published input wrote, with the bytes it wrote there: the
-- sink's own copy is told apart from a hand edit, so a republish replaces an
-- untouched file in place and removes the files the new manifest dropped,
-- while an edited file is never touched.
CREATE TABLE IF NOT EXISTS vault_files (
    vault_path TEXT PRIMARY KEY,
    artifact_id TEXT NOT NULL,
    folder TEXT NOT NULL,
    rel TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    written_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vault_files_folder ON vault_files(folder, artifact_id);
"""

RETIRED_PREFIX = retire_mod.RETIRED_PREFIX  # DW-38: a retired artifact's projection rows read `retired:<old path>`
RESOLVABLE_HOLDS = ("unmapped", "missing-target")
# Where an unmapped slug lands when nothing better is found (the resolver held it, or Jev held it
# again with unchanged evidence): <DEFAULT_LANDING>/<slug>, recorded as a resolution (decider
# `default`) that `--move-folder` can carry later. A mapping file key `$default` overrides it.
DEFAULT_LANDING = "Inbox/Artifacts"
# The vault editor (an Obsidian plugin) adds this key to every new note's frontmatter within
# seconds; a note that differs from the sink's bytes only by it is still the sink's own copy.
_EDITOR_FRONTMATTER_KEYS = ("pipeline-status:",)

_SLUG_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()+,@^-]*$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def strip_editor_frontmatter(data: bytes) -> bytes | None:
    """data without the vault editor's frontmatter additions (`pipeline-status:` lines, and the
    whole block when that was all it held), or None when there are none."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 3)
    if end < 0:
        return None
    lines = text[4:end].split("\n") if end > 4 else []
    kept = [line for line in lines if not line.startswith(_EDITOR_FRONTMATTER_KEYS)]
    if len(kept) == len(lines):
        return None
    rest = text[end + 5:]
    if not kept:
        return rest.encode("utf-8")
    return ("---\n" + "\n".join(kept) + "\n---\n" + rest).encode("utf-8")


def untouched_since_written(existing: bytes, written_sha: str, name: str) -> bool:
    """True when the file still holds the bytes the sink wrote (a markdown file may also carry
    the vault editor's own frontmatter key): nobody edited it, so the sink may replace it."""
    if sha256_bytes(existing) == written_sha:
        return True
    if name.lower().endswith(".md"):
        stripped = strip_editor_frontmatter(existing)
        return stripped is not None and sha256_bytes(stripped) == written_sha
    return False


def _safe_vault_rel(target: str) -> bool:
    parts = Path(target).parts
    return bool(target) and not target.startswith(("/", "\\")) and ".." not in parts and not any(
        p.startswith(".") for p in parts)


def load_default_landing(path: str | None) -> str:
    """The `$default` key of the mapping file (a vault-relative folder), else DEFAULT_LANDING."""
    if not path:
        return DEFAULT_LANDING
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return DEFAULT_LANDING
    value = raw.get("$default") if isinstance(raw, dict) else None
    if isinstance(value, str) and _safe_vault_rel(value.strip("/")):
        return value.strip("/")
    return DEFAULT_LANDING


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class FetchError(Exception):
    """An object read failed. permanent: it will never match (gone / forbidden);
    otherwise transient (timeout, connection error, 5xx) and worth a redelivery."""

    def __init__(self, message: str, *, permanent: bool):
        super().__init__(message)
        self.permanent = permanent


class Fetcher(Protocol):
    def fetch(self, url: str, max_bytes: int) -> bytes: ...


class UrllibFetcher:
    """Anonymous bounded https GET (stdlib only): no credentials, no auth header.

    Reads at most max_bytes and returns what it got; the caller compares the
    length with the manifest (asking for declared+1 detects an overrun).
    """

    _GONE = (403, 404, 410)

    def __init__(self, timeout: float = DEFAULT_FETCH_TIMEOUT_S):
        self.timeout = timeout

    def fetch(self, url: str, max_bytes: int) -> bytes:
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise FetchError("object url is not http(s)", permanent=True)
        request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"}, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310
                chunks: list[bytes] = []
                total = 0
                while total < max_bytes:
                    chunk = response.read(min(65536, max_bytes - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                return b"".join(chunks)
        except urllib.error.HTTPError as exc:
            raise FetchError(f"GET answered HTTP {exc.code}", permanent=exc.code in self._GONE) from exc
        except Exception as exc:  # noqa: BLE001 - timeout, reset, DNS, TLS, http.client.HTTPException: all transient
            raise FetchError(f"GET failed: {type(exc).__name__}", permanent=False) from exc


def private_locator(slug: str, name: str, path: str) -> str:
    """Locator of one minio-private object: s3://artifact-private/<slug>/<name>/<path>. The raw
    key, not percent-encoded, and not a URL anyone can GET (the bucket has no anonymous grant)."""
    return f"{PRIVATE_SCHEME}{PRIVATE_BUCKET}/{slug}/{name}/{path}"


def _s3_error_code(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    return str((error or {}).get("Code") or "") if isinstance(error, dict) else ""


class S3PrivateFetcher:
    """Bounded authenticated GET of an artifact-private object with the projector's OWN read-only
    credential (never the artifact-service one). boto3 is imported lazily, and a client is built
    on first use from ARTIFACT_VAULT_PRIVATE_S3_* (path-style, s3v4, like artifact-service).

    Errors: NoSuchKey / NotFound / 404 is permanent (the object will never match). Everything
    else is transient: a missing credential, AccessDenied (a mis-scoped credential must not
    become a permanent hold, unlike an anonymous 403), a connection error or a 5xx. Messages
    carry the error code only, never a credential, endpoint or key.
    """

    _GONE = frozenset({"NoSuchKey", "NotFound", "404"})

    def __init__(self, env: Mapping[str, str] | None = None, client: Any = None):
        self._env = os.environ if env is None else env
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        access = (self._env.get(PRIVATE_ACCESS_KEY_ENV) or "").strip()
        secret = (self._env.get(PRIVATE_SECRET_KEY_ENV) or "").strip()
        if not access or not secret:
            raise FetchError(
                f"private host credential is not configured ({PRIVATE_ACCESS_KEY_ENV} / {PRIVATE_SECRET_KEY_ENV})",
                permanent=False,
            )
        try:
            import boto3  # noqa: PLC0415  (lazy: only a private fact needs it)
            from botocore.config import Config  # noqa: PLC0415
        except ImportError as exc:
            raise FetchError(f"boto3 is not installed ({exc.name})", permanent=False) from None
        endpoint = (self._env.get(PRIVATE_ENDPOINT_ENV) or "").strip() or DEFAULT_PRIVATE_ENDPOINT
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access,
            aws_secret_access_key=secret,
            region_name="us-east-1",
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=5,
                read_timeout=30,
            ),
        )
        return self._client

    def fetch(self, url: str, max_bytes: int) -> bytes:
        if not url.startswith(PRIVATE_SCHEME):
            raise FetchError("not a private object locator", permanent=True)
        bucket, _, key = url[len(PRIVATE_SCHEME):].partition("/")
        if bucket != PRIVATE_BUCKET or not key:
            raise FetchError("private locator names another bucket", permanent=True)
        client = self._get_client()
        try:
            response = client.get_object(Bucket=bucket, Key=key)
        except FetchError:
            raise
        except Exception as exc:  # noqa: BLE001 - botocore ClientError, connection, timeout: by code
            code = _s3_error_code(exc)
            if code in self._GONE:
                raise FetchError(f"private GET answered {code}", permanent=True) from None
            raise FetchError(f"private GET failed: {code or type(exc).__name__}", permanent=False) from None
        body = response["Body"]
        try:
            chunks: list[bytes] = []
            total = 0
            while total < max_bytes:
                chunk = body.read(min(1 << 20, max_bytes - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            return b"".join(chunks)
        except Exception as exc:  # noqa: BLE001 - a broken stream is transient
            raise FetchError(f"private GET failed: {type(exc).__name__}", permanent=False) from None
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()


class HostDispatchFetcher:
    """One Fetcher over two: an `s3://artifact-private/...` locator goes to the private fetcher
    (the projector's own credential), everything else to the anonymous https fetcher. A locator
    can never reach the anonymous one, and a URL can never reach the credential."""

    def __init__(self, public: Fetcher, private: Fetcher):
        self.public = public
        self.private = private

    def fetch(self, url: str, max_bytes: int) -> bytes:
        return (self.private if url.startswith(PRIVATE_SCHEME) else self.public).fetch(url, max_bytes)


def object_url(base: str, slug: str, url_date: str, name: str, path: str) -> str:
    """Public URL of one minio-projects object: <base>/<slug>/<url_date>/<name>/<path>,
    each segment percent-encoded (the same shape as artifact-service's entry_url)."""
    parts = [slug, url_date, name, *path.split("/")]
    return base.rstrip("/") + "/" + "/".join(urllib.parse.quote(p) for p in parts)


_JSON_ESCAPE_RE = re.compile("[\x7f-\x9f\u2028\u2029\ufeff\ud800-\udfff]")
_TITLE_COLLAPSE_RE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]+")


def _yaml_str(value: Any) -> str:
    """A YAML double-quoted scalar: JSON string syntax, with the characters JSON
    leaves raw but YAML does not (C1 controls, line separators, lone surrogates)
    written as \\uXXXX escapes."""
    text = json.dumps(str(value), ensure_ascii=False)
    return _JSON_ESCAPE_RE.sub(lambda m: "\\u%04x" % ord(m.group(0)), text)


def pointer_reason_for(artifact: dict[str, Any]) -> str | None:
    """Why a fact is pointer-only (host, then size, then a null sha256), or None
    when its files are fetchable."""
    host = artifact.get("host")
    if host not in ("minio-projects", PRIVATE_HOST):
        return f"host {host} is pointer-only"
    if int(artifact.get("bytes_total") or 0) > MAX_FETCH_BYTES_TOTAL:
        return "over 64 MiB"
    if any(item.get("sha256") is None for item in artifact.get("files") or []):
        return "a file has no sha256"
    return None


def pointer_note(plan: "PublishedPlan", vault_folder: str | None) -> bytes:
    """The `<name>.md` pointer note for a published fact.

    Built only from an allowlist of fact fields (title, kind, host, slug, date,
    artifact id, and the entry URL of a PUBLIC host), so a share token, a share
    URL, `share_token_sha256`, the agent and the machine can never reach the
    vault. Deterministic for a fact and its actual folder name, and
    location-stable: no fact id, manifest digest, file list or byte count, so a
    republish of one location with other bytes rewrites nothing.
    """
    title = plan.title or plan.name
    link = plan.entry_url if plan.host in PUBLIC_HOSTS and plan.entry_url else None
    if link is not None and _SHARE_URL_RE.search(link):
        link = None  # a share-shaped URL is a bearer secret whatever the host says
    heading = _TITLE_COLLAPSE_RE.sub(" ", title).strip() or plan.name
    front = [
        "---",
        "artifact: pointer",
        f"title: {_yaml_str(title)}",
        f"kind: {_yaml_str(plan.kind)}",
        f"host: {_yaml_str(plan.host)}",
        f"project: {_yaml_str(plan.slug)}",
        f"date: {_yaml_str(plan.date_folder)}",
        f"artifact_id: {_yaml_str(plan.artifact_id)}",
    ]
    if link is not None:
        front.append(f"entry_url: {_yaml_str(link)}")
    if vault_folder is not None:
        front.append(f"vault_folder: {_yaml_str(vault_folder)}")
    front.append("---")
    if link is not None:
        link_line = f"- Link: <{link}>" if not re.search(r"[\s<>]", link) else f"- Link: {_TITLE_COLLAPSE_RE.sub(' ', link)}"
    elif plan.host == "minio-share":
        link_line = "- Link: not recorded (share links are bearer secrets)"
    elif plan.host == PRIVATE_HOST:
        link_line = "- Link: not recorded (private host, no link)"
    else:
        link_line = "- Link: not recorded (this host has no public link)"
    if vault_folder is not None:
        where = f"- Vault copy: `{_TITLE_COLLAPSE_RE.sub(' ', vault_folder)}/` next to this note"
    else:
        where = f"- Bytes: not in the vault ({plan.pointer_reason or 'pointer-only'})"
    body = [
        f"# {heading}",
        "",
        f"- Kind: {_TITLE_COLLAPSE_RE.sub(' ', plan.kind)} \u00b7 Host: {plan.host} \u00b7 Date: {plan.date_folder}",
        link_line,
        where,
    ]
    if plan.skipped:
        shown = ", ".join(f"`{_TITLE_COLLAPSE_RE.sub(' ', p)}`" for p in plan.skipped[:5])
        more = f" and {len(plan.skipped) - 5} more" if len(plan.skipped) > 5 else ""
        body.append(f"- Not copied (hidden or over-long names stay at the link): {shown}{more}")
    return ("\n".join(front) + "\n\n" + "\n".join(body) + "\n").encode("utf-8")


def pointer_note_identity(data: bytes) -> str | None:
    """The artifact_id of a pointer note (as written, or after an editor
    re-serialised its frontmatter with or without quotes), else None."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, sep, value = line.partition(":")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        fields[key.strip()] = value
    if fields.get("artifact") != "pointer":
        return None
    return fields.get("artifact_id") or None


@dataclass
class PublishedFile:
    path: str
    sha256: str
    bytes: int
    url: str


@dataclass
class PublishedPlan:
    """Everything a published fact needs, decided before any byte moves."""

    envelope: dict[str, Any]
    event_id: str
    artifact_id: str
    slug: str
    name: str
    date_folder: str
    manifest_sha256: str
    files: list[PublishedFile]
    title: str = ""
    kind: str = ""
    host: str = ""
    entry_url: str | None = None
    pointer_reason: str | None = None  # set: pointer-only (note only, nothing fetched)
    skipped: list[str] = field(default_factory=list)  # manifest paths not copied (hidden or over-long segment)


@dataclass
class FetchOutcome:
    """What the fetch phase learned. ok: blobs line up with plan.files, verified."""

    ok: bool
    blobs: list[bytes] = field(default_factory=list)
    permanent: bool = False  # not ok: the object will never match (hold) vs transient (retry)
    reason: str = ""


class MappingError(ValueError):
    """The vault mapping is missing, malformed, or unsafe."""


def load_mapping(path: str | None) -> dict[str, str]:
    """Load and validate the explicit slug -> vault project dir mapping.

    Rules: a JSON object; keys are registry slugs; values are existing
    directories directly under the vault root. Values must not be absolute,
    must not escape the root (.. or leading slash), and must not collide
    after case-folding (a plain Syncthing tree on Linux is case-sensitive
    today, but the operator's canonical names come from DeLoDocs/AGENTS.md
    and we refuse ambiguity at config time).
    """
    if not path:
        raise MappingError(
            "ARTIFACT_VAULT_MAPPING is required: projection targets are "
            "explicit operator config, never guessed"
        )
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise MappingError(f"cannot read mapping {path}: {exc}") from exc
    if not isinstance(raw, dict) or not raw:
        raise MappingError("mapping must be a non-empty JSON object of slug -> directory")
    raw = {k: v for k, v in raw.items() if not k.startswith("$")}
    seen_folded: dict[str, str] = {}
    mapping: dict[str, str] = {}
    for slug, target in raw.items():
        if not isinstance(slug, str) or not _SLUG_RE.match(slug):
            raise MappingError(f"mapping key {slug!r} is not a canonical slug")
        if not isinstance(target, str) or not target:
            raise MappingError(f"mapping[{slug!r}] must be a non-empty string")
        parts = [p for p in Path(target).parts if p not in ("/", "\\")]
        if target.startswith("/") or target.startswith("\\") or ".." in Path(target).parts:
            raise MappingError(
                f"mapping[{slug!r}] = {target!r} must be a directory name relative "
                "to the vault root, not an absolute path or traversal"
            )
        if any(p.startswith(".") and p not in (".", "..") for p in parts):
            raise MappingError(f"mapping[{slug!r}] = {target!r} has hidden components")
        folded = target.casefold()
        # Several slugs may share one folder (tolt, tower-of-lost-things and
        # lost-things-forge all live in Projects/TowerOfLostThings); only two
        # spellings of one folder are ambiguous.
        if folded in seen_folded and seen_folded[folded] != target:
            raise MappingError(
                f"mapping[{slug!r}] = {target!r} case-collides with "
                f"{seen_folded[folded]!r}"
            )
        seen_folded[folded] = target
        mapping[slug] = target
    return mapping


def event_date_folder(event_time: str, tz_name: str) -> str:
    """YYYY-MM-DD of the event time in the configured zone (vault local day)."""
    value = event_time.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        # Envelope times are UTC by contract; a naive value is treated as UTC.
        from datetime import timezone

        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(ZoneInfo(tz_name))
    return local.strftime("%Y-%m-%d")


def safe_filename(title: str) -> str:
    """A filesystem-safe name derived from the artifact title."""
    name = title.strip().replace("/", "-").replace("\\", "-").replace("\x00", "")
    name = re.sub(r"\s+", " ", name)
    if not name or name in (".", ".."):
        name = "artifact"
    if not _SAFE_NAME_RE.match(name):
        name = "artifact"
    return name[:120]


def _open_dir_nofollow(name: str, dir_fd: int | None = None) -> int:
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)


def _fsync_dir_by_fd(fd: int) -> None:
    os.fsync(fd)


class VaultWriter:
    """Writes artifact bytes under the vault root; never overwrites anything.

    Race-safe by construction:
      - every path component below the root is opened as a directory through
        the parent's fd with O_NOFOLLOW (a symlinked project/date dir is
        refused, never followed);
      - destination files are created via O_EXCL tmp + fsync + atomic hard
        link (link(2) fails with EEXIST when a competitor won the name, so
        an existing file — human-written or otherwise — can NEVER be
        replaced, at any interleaving);
      - directories are fsynced after creation and after each file link so a
        crash cannot lose a completed write.
    """

    def __init__(self, vault_root: Path, mapping: dict[str, str]):
        if vault_root.is_symlink():
            raise MappingError(f"vault root {vault_root} is a symlink; refusing")
        vault_root.mkdir(parents=True, exist_ok=True)
        self.root = vault_root.resolve(strict=False)
        self.mapping = mapping

    def project_dir_for(self, slug: str) -> Path:
        target = self.mapping.get(slug)
        if target is None:
            raise MappingError(
                f"project slug {slug!r} has no explicit vault mapping; holding"
            )
        return self.root / target

    def project_dir_missing(self, slug: str) -> str | None:
        """Why the mapped project dir is unusable, or None when it exists.

        The projector creates ONLY date folders and files below an existing
        project dir — never the project dir itself. When the vault is
        reorganised (2026-11-14: Projects/ was moved to Ideas/Projects/ and
        the old mkdir-everything walk silently regrew a shadow Projects/ at
        the root for four days), the artifact is held instead, so the
        mismatch is loud (--status nonzero, --holds, a WARNING per event)
        rather than a parallel tree nobody notices.
        """
        target = self.project_dir_for(slug)
        if target.is_symlink():
            return f"mapped project dir {target} is a symlink"
        if not target.is_dir():
            return f"mapped project dir {target} does not exist (vault reorganised? fix the mapping or restore the dir)"
        return None

    def missing_targets(self) -> dict[str, str]:
        """slug -> reason for every mapped project dir that is unusable."""
        out: dict[str, str] = {}
        for slug in self.mapping:
            reason = self.project_dir_missing(slug)
            if reason:
                out[slug] = reason
        return out

    def destination(self, *, slug: str, date_folder: str, title: str, render: bool = False, render_media_type: str | None = None) -> Path:
        if not _DATE_RE.match(date_folder):
            raise MappingError(f"bad date folder {date_folder!r}")
        directory = self.project_dir_for(slug) / date_folder
        name = safe_filename(title)
        if render:
            stem = Path(name).stem
            from artifact_lib import MEDIA_TYPE_EXTENSIONS

            ext = MEDIA_TYPE_EXTENSIONS.get(str(render_media_type or ""), None)
            if ext is None:
                ext = Path(name).suffix or ".render"
            name = f"{stem}.render{ext}"
        return directory / name

    def _ensure_dir_walk(self, components: list[str]) -> int:
        """Open the vault root then walk components (mkdir+O_NOFOLLOW each)."""
        fd, _actual = self._walk(components)
        return fd

    @staticmethod
    def _is_regular_entry(dir_fd: int, name: str) -> bool:
        """True when `name` under dir_fd is a regular FILE (never follows a symlink)."""
        try:
            return stat_module.S_ISREG(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
        except OSError:
            return False

    @staticmethod
    def _is_directory_entry(dir_fd: int, name: str) -> bool:
        """True when `name` under dir_fd is a real DIRECTORY (a symlink to one is not)."""
        try:
            return stat_module.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
        except OSError:
            return False

    def _walk(
        self,
        components: list[str],
        *,
        subst_from: int | None = None,
        subst_token: str | None = None,
    ) -> tuple[int, list[str]]:
        """Open the vault root then walk components (mkdir+O_NOFOLLOW each).

        Returns (fd of the last directory, the components actually used). When
        a component at index >= subst_from is an existing regular FILE (two
        inputs meeting: another writer's file already holds the folder's
        name) the deterministic sibling `<comp>-<subst_token[:8]>` is used
        instead, the same way a conflicting file gets `-<sha8>`. A symlink
        anywhere is still refused, never followed.
        """
        try:
            fd = _open_dir_nofollow(str(self.root))
        except OSError as exc:
            raise MappingError(f"vault root {self.root} refused (symlink?): {exc}") from exc
        actual: list[str] = []
        for index, comp in enumerate(components):
            try:
                child = _open_dir_nofollow(comp, fd)
            except FileNotFoundError:
                try:
                    os.mkdir(comp, 0o755, dir_fd=fd)
                    _fsync_dir_by_fd(fd)
                    child = _open_dir_nofollow(comp, fd)
                except OSError as exc:
                    os.close(fd)
                    raise MappingError(f"vault path component {comp!r} unusable: {exc}") from exc
            except OSError as exc:  # ELOOP (symlink), ENOTDIR, …
                if (
                    subst_token
                    and subst_from is not None
                    and index >= subst_from
                    and self._is_regular_entry(fd, comp)
                ):
                    comp = f"{comp}-{subst_token[:8]}"
                    try:
                        try:
                            child = _open_dir_nofollow(comp, fd)
                        except FileNotFoundError:
                            os.mkdir(comp, 0o755, dir_fd=fd)
                            _fsync_dir_by_fd(fd)
                            child = _open_dir_nofollow(comp, fd)
                    except OSError as exc2:
                        os.close(fd)
                        raise MappingError(
                            f"vault path component {comp!r} unusable (sibling of a file): {exc2}"
                        ) from exc2
                else:
                    os.close(fd)
                    raise MappingError(f"vault path component {comp!r} refused (symlink?): {exc}") from exc
            os.close(fd)
            fd = child
            actual.append(comp)
        return fd, actual

    def read_existing(self, path: Path) -> bytes | None:
        """Bytes of the regular file at path, or None when it (or a directory on
        the way) does not exist or is not a regular file. Creates nothing; every
        component is opened through its parent's fd with O_NOFOLLOW."""
        rel = path.relative_to(self.root)
        try:
            fd = _open_dir_nofollow(str(self.root))
        except OSError:
            return None
        try:
            for comp in rel.parts[:-1]:
                try:
                    child = _open_dir_nofollow(comp, fd)
                except OSError:
                    return None
                os.close(fd)
                fd = child
            if not self._is_regular_entry(fd, rel.parts[-1]):
                return None
            try:
                return self._read_file_via_fd(fd, rel.parts[-1])
            except (MappingError, OSError):
                return None
        finally:
            os.close(fd)

    def _link_no_clobber(self, dir_fd: int, tmp_name: str, final_name: str) -> bool:
        """Atomically link tmp -> final; False when final already exists."""
        try:
            os.link(tmp_name, final_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            _fsync_dir_by_fd(dir_fd)
            return True
        except FileExistsError:
            return False

    def _read_file_via_fd(self, dir_fd: int, name: str) -> bytes | None:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            # ELOOP (symlink at the destination) etc.: refuse, never follow.
            raise MappingError(f"vault entry {name!r} refused (symlink?): {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat_module.S_ISREG(st.st_mode):
                raise MappingError(f"vault entry {name!r} is not a regular file")
            if st.st_size > MAX_CAPTURE_BYTES:
                raise MappingError(f"vault entry {name!r} exceeds size bound")
            chunks = []
            total = 0
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_CAPTURE_BYTES:
                    raise MappingError(f"vault entry {name!r} exceeds size bound")
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(fd)

    def write(
        self,
        *,
        path: Path,
        data: bytes,
        sha: str,
        subst_from: int | None = None,
        subst_token: str | None = None,
        owned_sha: str | None = None,
    ) -> tuple[str, Path]:
        """Write data at path; never overwrite a file the sink does not own untouched.

        Returns (outcome, actual_path): outcome is 'written' | 'identical' |
        'kept-new' | 'replaced' | 'edited'. A conflicting existing entry (a file with different bytes,
        or a DIRECTORY at the file's name) keeps its name; the new bytes go to
        a DETERMINISTIC content-addressed sibling `<stem>-<sha8><suffix>` —
        same content always lands at the same suffix, so a crash between file
        and DB record replays to the same path instead of duplicating. A
        regular file sitting where a directory is needed (component index >=
        subst_from) gets the deterministic sibling directory
        `<comp>-<subst_token[:8]>`. Refuses symlinks anywhere on the path.

        owned_sha (the published input's record of what it last wrote at this path): when the
        file still holds exactly those bytes (a markdown file may also carry the vault editor's
        frontmatter key), nobody edited it, so it is replaced atomically ('replaced'); when the
        incoming bytes ARE those bytes and the file differs, the edit is kept ('edited'). Any
        other difference is a hand edit and takes the sibling as above.
        """
        rel = path.relative_to(self.root)
        components = rel.parts[:-1]
        final_name = rel.parts[-1]
        stem = Path(final_name).stem
        suffix = Path(final_name).suffix
        dir_fd, actual_components = self._walk(
            list(components), subst_from=subst_from, subst_token=subst_token
        )
        path = self.root.joinpath(*actual_components, final_name)
        try:
            if self._is_directory_entry(dir_fd, final_name):
                existing: bytes | None = b""  # placeholder: a folder holds the name
                folder_in_the_way = True
            else:
                folder_in_the_way = False
                try:
                    existing = self._read_file_via_fd(dir_fd, final_name)
                except MappingError:
                    raise
                except OSError as exc:
                    raise MappingError(f"vault destination {final_name!r} refused: {exc}") from exc
            if not folder_in_the_way and existing is not None and sha256_bytes(existing) == sha:
                return "identical", path
            if not folder_in_the_way and existing is not None and owned_sha is not None:
                if sha == owned_sha:
                    # The sink wrote these very bytes here before and someone edited them since:
                    # the edit wins, and the same bytes again are no new version (no sibling).
                    return "edited", path
                if untouched_since_written(existing, owned_sha, final_name) and self._replace_untouched(
                    dir_fd, final_name, data, owned_sha
                ):
                    # The sink's own copy, untouched since: a republish replaces it in place.
                    return "replaced", path
            if existing is not None:
                # Deterministic content-addressed sibling; verify an existing
                # sibling of the same name has OUR bytes (it always should).
                cand = f"{stem}-{sha[:8]}{suffix}"
                cand_existing = self._read_file_via_fd(dir_fd, cand)
                if cand_existing is not None:
                    if sha256_bytes(cand_existing) == sha:
                        return "kept-new", path.with_name(cand)
                    raise MappingError(
                        f"vault suffix collision at {cand!r} with different bytes"
                    )
                tmp = f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                tfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=dir_fd)
                try:
                    os.write(tfd, data)
                    os.fsync(tfd)
                finally:
                    os.close(tfd)
                try:
                    if self._link_no_clobber(dir_fd, tmp, cand):
                        return "kept-new", path.with_name(cand)
                    if self._read_file_via_fd(dir_fd, cand) == data:
                        return "kept-new", path.with_name(cand)
                    raise MappingError(f"vault race on suffix {cand!r}")
                finally:
                    try:
                        os.unlink(tmp, dir_fd=dir_fd)
                    except OSError:
                        pass
            # No existing file: O_EXCL tmp + link no-clobber.
            tmp = f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
            tfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=dir_fd)
            try:
                os.write(tfd, data)
                os.fsync(tfd)
            finally:
                os.close(tfd)
            try:
                if self._link_no_clobber(dir_fd, tmp, final_name):
                    return "written", path
                # Lost the race: identical bytes means done; different bytes
                # (or a folder) means a competitor owns the name -> suffix.
                if self._is_directory_entry(dir_fd, final_name):
                    raced = None
                else:
                    raced = self._read_file_via_fd(dir_fd, final_name)
                if raced is not None and sha256_bytes(raced) == sha:
                    return "identical", path
                cand = f"{stem}-{sha[:8]}{suffix}"
                if self._link_no_clobber(dir_fd, tmp, cand):
                    return "kept-new", path.with_name(cand)
                if self._read_file_via_fd(dir_fd, cand) == data:
                    return "kept-new", path.with_name(cand)
                raise MappingError(f"vault race exhausted at {path}")
            finally:
                try:
                    os.unlink(tmp, dir_fd=dir_fd)
                except OSError:
                    pass
        finally:
            os.close(dir_fd)

    def _replace_untouched(self, dir_fd: int, name: str, data: bytes, owned_sha: str) -> bool:
        """Atomically replace `name` (tmp + fsync + rename) only while it still holds the sink's
        own untouched bytes; False (nothing replaced) when it changed in the meantime."""
        tmp = f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        tfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=dir_fd)
        try:
            os.write(tfd, data)
            os.fsync(tfd)
        finally:
            os.close(tfd)
        try:
            current = self._read_file_via_fd(dir_fd, name)
            if current is None or not untouched_since_written(current, owned_sha, name):
                return False
            os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            _fsync_dir_by_fd(dir_fd)
            return True
        except OSError:
            return False
        finally:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except OSError:
                pass

    def remove_if_untouched(self, path: Path, written_sha: str, *, keep: Path) -> str:
        """Remove the file at path when it still holds the sink's own bytes ('removed'), then any
        directory the removal emptied, up to but never including `keep`. 'edited' (someone changed
        it: left alone) | 'gone' (nothing there, or not a regular file). Never follows a symlink."""
        rel = path.relative_to(self.root)
        keep_depth = len(keep.relative_to(self.root).parts)
        try:
            fds = [_open_dir_nofollow(str(self.root))]
        except OSError:
            return "gone"
        try:
            for comp in rel.parts[:-1]:
                try:
                    fds.append(_open_dir_nofollow(comp, fds[-1]))
                except OSError:
                    return "gone"
            name = rel.parts[-1]
            if not self._is_regular_entry(fds[-1], name):
                return "gone"
            try:
                current = self._read_file_via_fd(fds[-1], name)
            except (MappingError, OSError):
                return "gone"
            if current is None:
                return "gone"
            if not untouched_since_written(current, written_sha, name):
                return "edited"
            os.unlink(name, dir_fd=fds[-1])
            _fsync_dir_by_fd(fds[-1])
            # fds[i] is the directory rel.parts[i-1]; prune emptied ones below `keep`.
            for i in range(len(fds) - 1, keep_depth, -1):
                try:
                    os.rmdir(rel.parts[i - 1], dir_fd=fds[i - 1])
                except OSError:
                    break
            return "removed"
        finally:
            for fd in fds:
                os.close(fd)


class ProjectorState:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.db_path)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._db.commit()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def seen(self, event_id: str) -> bool:
        cur = self._db.execute("SELECT 1 FROM projections WHERE event_id = ?", (event_id,))
        return cur.fetchone() is not None

    def record(self, row: dict[str, Any]) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO projections (event_id, artifact_id, revision, project_slug, vault_path, projected_at) "
                "VALUES (:event_id, :artifact_id, :revision, :project_slug, :vault_path, :projected_at)",
                row,
            )

    def add_hold(self, *, kind: str, reason: str, event_id: str, envelope: dict[str, Any]) -> str:
        hold_id = uuid.uuid5(uuid.NAMESPACE_URL, f"vault-hold:{kind}:{event_id}").hex
        with self._db:
            self._db.execute(
                "INSERT INTO holds (hold_id, kind, reason, event_id, envelope_json, held_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (hold_id) DO UPDATE SET "
                # A fact that cycles back to a hold kind it was superseded out of
                # must re-open that hold; DO NOTHING would leave every hold of the
                # fact resolved and the fact silently unprojected.
                "resolution = NULL, reason = excluded.reason, held_at = excluded.held_at "
                "WHERE holds.resolution IS NOT NULL",
                (hold_id, kind, reason, event_id, json.dumps(envelope, ensure_ascii=False), _now()),
            )
        return hold_id

    def held_event_ids(self) -> set[str]:
        """Event ids that carry an unresolved hold (any kind)."""
        cur = self._db.execute("SELECT event_id FROM holds WHERE resolution IS NULL")
        return {row["event_id"] for row in cur.fetchall()}

    def holds(self, include_resolved: bool = False) -> list[dict[str, Any]]:
        cur = self._db.execute("SELECT * FROM holds ORDER BY held_at")
        rows = []
        for row in cur.fetchall():
            d = dict(row)
            if d.get("resolution") is None or include_resolved:
                d.pop("envelope_json", None)
                rows.append(d)
        return rows

    def hold_envelope(self, hold_id: str) -> dict[str, Any] | None:
        cur = self._db.execute("SELECT envelope_json FROM holds WHERE hold_id = ?", (hold_id,))
        row = cur.fetchone()
        return json.loads(row["envelope_json"]) if row else None

    def hold_kind(self, hold_id: str) -> str | None:
        cur = self._db.execute("SELECT kind FROM holds WHERE hold_id = ?", (hold_id,))
        row = cur.fetchone()
        return row["kind"] if row else None

    def resolve_hold(self, hold_id: str, resolution: dict[str, Any]) -> bool:
        with self._db:
            cur = self._db.execute("SELECT 1 FROM holds WHERE hold_id = ?", (hold_id,))
            if cur.fetchone() is None:
                return False
            self._db.execute(
                "UPDATE holds SET resolution = ? WHERE hold_id = ?",
                (json.dumps(resolution), hold_id),
            )
            return True

    def held_slugs(self) -> dict[str, str]:
        """slug -> hold kind for every unresolved resolvable hold (missing-target wins)."""
        cur = self._db.execute(
            "SELECT json_extract(envelope_json, '$.data.project.slug') AS slug, kind "
            "FROM holds WHERE resolution IS NULL AND kind IN (?, ?)",
            RESOLVABLE_HOLDS,
        )
        out: dict[str, str] = {}
        for row in cur.fetchall():
            if isinstance(row["slug"], str):
                if out.get(row["slug"]) != "missing-target":
                    out[row["slug"]] = row["kind"]
        return out

    def held_for_slug(self, slug: str) -> list[str]:
        cur = self._db.execute(
            "SELECT hold_id FROM holds WHERE resolution IS NULL AND kind IN (?, ?) "
            "AND json_extract(envelope_json, '$.data.project.slug') = ? ORDER BY held_at",
            (*RESOLVABLE_HOLDS, slug),
        )
        return [row["hold_id"] for row in cur.fetchall()]

    def record_resolution(self, decision: dict[str, Any], *, applied: bool, outcome: dict[str, Any] | None) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO resolutions (slug, decided_at, hold_kind, action, target, confidence, decider, "
                "fingerprint, applied, outcome_json, decision_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    decision["slug"], _now(), decision["hold_kind"], decision["action"], decision.get("target"),
                    decision.get("confidence"), decision["decider"], decision["fingerprint"], int(applied),
                    json.dumps(outcome) if outcome is not None else None, json.dumps(decision, default=str),
                ),
            )

    def rewrite_projection_paths(self, moves: dict[str, str]) -> int:
        """Point projection rows (and the sink's owned-file rows) at files an operator moved."""
        n = 0
        with self._db:
            for old, new in moves.items():
                n += self._db.execute(
                    "UPDATE projections SET vault_path = ? WHERE vault_path = ?", (new, old)
                ).rowcount
                row = self._db.execute("SELECT rel FROM vault_files WHERE vault_path = ?", (old,)).fetchone()
                if row is not None:
                    rel = row["rel"]
                    folder = new[: -len(rel) - 1] if new.endswith("/" + rel) else str(Path(new).parent)
                    self._db.execute(
                        "UPDATE OR REPLACE vault_files SET vault_path = ?, folder = ? WHERE vault_path = ?",
                        (new, folder, old),
                    )
        return n

    def projections_of(self, artifact_id: str) -> list[dict[str, Any]]:
        cur = self._db.execute(
            "SELECT * FROM projections WHERE artifact_id = ? ORDER BY projected_at, event_id", (artifact_id,)
        )
        return [dict(r) for r in cur.fetchall()]

    def owned_files_of(self, artifact_id: str) -> list[dict[str, Any]]:
        cur = self._db.execute("SELECT * FROM vault_files WHERE artifact_id = ? ORDER BY vault_path", (artifact_id,))
        return [dict(r) for r in cur.fetchall()]

    def retire_artifact(self, artifact_id: str, prefix: str) -> dict[str, int]:
        """DW-38. Tombstone the artifact's projection rows (the event ids stay 'seen', so a replay or a backfill of
        the old facts projects nothing; the old path stays readable after the prefix) and drop its ownership rows."""
        with self._db:
            n = self._db.execute(
                "UPDATE projections SET vault_path = ? || vault_path WHERE artifact_id = ? AND substr(vault_path, 1, ?) != ?",
                (prefix, artifact_id, len(prefix), prefix),
            ).rowcount
            m = self._db.execute("DELETE FROM vault_files WHERE artifact_id = ?", (artifact_id,)).rowcount
        return {"projections": n, "vault_files": m}

    def repoint_projections(self, artifact_id: str, old: str, new: str) -> int:
        """Point ONE artifact's projection rows from folder `old` to `new` (a split of a folder two artifacts
        shared; `rewrite_projection_paths` is by path and would drag the other artifact along)."""
        with self._db:
            return self._db.execute(
                "UPDATE projections SET vault_path = ? WHERE vault_path = ? AND artifact_id = ?",
                (new, old, artifact_id),
            ).rowcount

    # ── the published input's own files ───────────────────────────────────

    def owned_file(self, vault_path: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM vault_files WHERE vault_path = ?", (vault_path,)).fetchone()
        return dict(row) if row else None

    def own_file(self, *, vault_path: str, artifact_id: str, folder: str, rel: str, sha256: str) -> None:
        """Record what the sink wrote at vault_path; another artifact's row is never taken over."""
        with self._db:
            self._db.execute(
                "INSERT INTO vault_files (vault_path, artifact_id, folder, rel, sha256, written_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (vault_path) DO UPDATE SET "
                "sha256 = excluded.sha256, folder = excluded.folder, rel = excluded.rel, "
                "written_at = excluded.written_at WHERE vault_files.artifact_id = excluded.artifact_id",
                (vault_path, artifact_id, folder, rel, sha256, _now()),
            )

    def disown_file(self, vault_path: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM vault_files WHERE vault_path = ?", (vault_path,))

    def owned_files_in(self, folder: str, artifact_id: str) -> list[dict[str, Any]]:
        cur = self._db.execute(
            "SELECT * FROM vault_files WHERE folder = ? AND artifact_id = ? ORDER BY vault_path",
            (folder, artifact_id),
        )
        return [dict(r) for r in cur.fetchall()]

    def folder_owners(self, vault_path: str) -> set[str]:
        """artifact_ids already projected into this folder (published rows record the folder)."""
        cur = self._db.execute("SELECT DISTINCT artifact_id FROM projections WHERE vault_path = ?", (vault_path,))
        return {row["artifact_id"] for row in cur.fetchall()}

    def record_operator_mapping(self, slug: str, target: str, *, hold_kind: str, outcome: dict[str, Any]) -> None:
        """An operator's own mapping, recorded like a resolver decision (decider=operator)."""
        self.record_resolution(
            {"slug": slug, "hold_kind": hold_kind, "action": "map", "target": target, "confidence": 1.0,
             "decider": "operator", "fingerprint": "operator", "reason": "operator mapping"},
            applied=True, outcome=outcome,
        )

    def last_resolution(self, slug: str) -> dict[str, Any] | None:
        cur = self._db.execute(
            "SELECT * FROM resolutions WHERE slug = ? ORDER BY rowid DESC LIMIT 1", (slug,)
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def resolutions(self, limit: int = 100) -> list[dict[str, Any]]:
        cur = self._db.execute(
            "SELECT slug, decided_at, hold_kind, action, target, confidence, decider, applied, outcome_json, "
            "json_extract(decision_json, '$.reason') AS reason FROM resolutions ORDER BY rowid DESC LIMIT ?",
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]

    def counts(self) -> dict[str, Any]:
        cur = self._db.execute(
            "SELECT project_slug, COUNT(*) AS n FROM projections GROUP BY project_slug"
        )
        return {row["project_slug"]: row["n"] for row in cur.fetchall()}

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "ProjectorState":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class Projector:
    def __init__(
        self,
        *,
        state: ProjectorState,
        writer: VaultWriter,
        store_root: Path,
        tz: str,
        mapping_path: Path | None = None,
        fetcher: Fetcher | None = None,
        projects_base_url: str | None = None,
        history: Callable[[str], Mapping[str, Mapping[str, int]]] | None = None,
    ):
        self.state = state
        self.writer = writer
        # artifact_id -> {manifest path: {sha256: bytes}} over every fact the artifact ever published. Only
        # asked on the rare republish whose primary file has no ownership row (a file written before the
        # epic 4 gate); None (tests, offline runs) keeps the old behaviour: the new bytes take a sibling.
        self.history = history
        self.store_root = store_root
        self.tz = tz
        self.mapping_path = mapping_path
        self.fetcher: Fetcher = fetcher if fetcher is not None else HostDispatchFetcher(
            UrllibFetcher(float(_env("ARTIFACT_VAULT_FETCH_TIMEOUT_S", str(DEFAULT_FETCH_TIMEOUT_S)))),
            S3PrivateFetcher(),
        )
        self.projects_base_url = (
            projects_base_url
            if projects_base_url is not None
            else _env("ARTIFACT_VAULT_PROJECTS_BASE_URL", DEFAULT_PROJECTS_BASE_URL)
        )
        self._mapping_stamp = self._stamp()
        self.default_landing = load_default_landing(str(mapping_path) if mapping_path else None)

    def _stamp(self) -> tuple[int, int] | None:
        if self.mapping_path is None:
            return None
        try:
            st = os.stat(self.mapping_path)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def refresh_mapping(self) -> bool:
        """Pick up edits to the mapping file (another CLI, a hand edit) without a restart.

        A file that no longer validates is logged and ignored: the last good
        mapping stays live.
        """
        stamp = self._stamp()
        if stamp is None or stamp == self._mapping_stamp:
            return False
        self._mapping_stamp = stamp
        try:
            mapping = load_mapping(str(self.mapping_path))
        except (MappingError, OSError, ValueError) as exc:
            log.error("mapping file changed but is invalid (%s); keeping the previous mapping", exc)
            return False
        if mapping != self.writer.mapping:
            log.info("mapping file changed: %d -> %d slugs", len(self.writer.mapping), len(mapping))
            self.writer.mapping = mapping
        self.default_landing = load_default_landing(str(self.mapping_path))
        return True

    def move_folder(self, src: str, dst: str, *, rewrite_links: bool = True, remap: bool = True) -> dict[str, Any]:
        """Merge vault folder src into dst and carry everything that pointed at src.

        Files move (identical duplicates dropped, conflicts suffixed), every slug
        mapped to src is remapped to dst, projection rows follow their files,
        and vault links into the moved files are rewritten.

        remap=False moves one batch and leaves the slugs where they are (src is kept, empty):
        the placement of a directory-name slug such as `tmp` or `page`, whose next artifact
        may belong to another project entirely, is decided per batch, never per slug.
        """
        if self.mapping_path is None:
            raise MappingError("no mapping file configured; cannot remap")
        self.refresh_mapping()
        report = vault_moves.merge_folder(self.writer.root, src, dst)
        moves = report.pop("moves")
        remapped = sorted(s for s, t in self.writer.mapping.items() if t == src) if remap else []
        for slug in remapped:
            self.write_mapping(slug, dst)
            self.state.record_operator_mapping(slug, dst, hold_kind="moved",
                                               outcome={"moved_from": src})
        if not remap and any(t == src for t in self.writer.mapping.values()):
            (self.writer.root / src).mkdir(exist_ok=True)  # its slugs still land there
        report["remapped"] = remapped
        report["projection_rows"] = self.state.rewrite_projection_paths(moves)
        report["relinked_notes"] = vault_moves.rewrite_links(self.writer.root, moves) if rewrite_links else []
        self._mapping_stamp = self._stamp()
        log.info("moved %s -> %s: %s", src, dst, {k: v for k, v in report.items() if k != "relinked_notes"})
        return report

    def handle(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """Project one artifact event (created or published). Returns a status dict.

        Outcomes: projected (files and/or the pointer note written) | duplicate
        | ignored | held (durable, needs operator mapping or a fetch-mismatch look) | deadletter (malformed envelope or unsafe path,
        durable) | error (transient: missing blob, fetch failure — nak/retry).
        """
        if envelope.get("type") == PUBLISHED_TYPE:
            result, plan = self.prepare_published(envelope)
            if result is not None:
                return result
            return self.commit_published(plan, self.fetch_published(plan))
        return self._handle_created(envelope)

    async def handle_async(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """handle(), but the published fetch phase runs in a worker thread.

        Every sqlite/vault touch (prepare, commit) stays on the calling
        (loop) thread; only the network reads, which touch no state, leave it.
        """
        if envelope.get("type") != PUBLISHED_TYPE:
            return self.handle(envelope)
        result, plan = self.prepare_published(envelope)
        if result is not None:
            return result
        # A pointer-only plan has no files: nothing to fetch, so no worker thread.
        outcome = await asyncio.to_thread(self.fetch_published, plan) if plan.files else self.fetch_published(plan)
        return self.commit_published(plan, outcome)

    # ── published input: fact-only fetch, verify, write ────────────────────

    def _published_hold(self, kind: str, reason: str, event_id: str, envelope: dict[str, Any]) -> str:
        return self.state.add_hold(kind=kind, reason=reason, event_id=event_id, envelope=envelope)

    def _hold_ref(self, kind: str, reason: str, event_id: str, envelope: dict[str, Any], record: bool) -> str:
        """Record the hold (and name it in the result detail), or, on a dry run, record nothing."""
        if not record:
            return "dry run, nothing recorded"
        return self._published_hold(kind, reason, event_id, envelope)[:8] + "…"

    @staticmethod
    def _unsafe_segment(segment: str) -> bool:
        """The published safe-segment rule for the artifact NAME (the folder and note name; NOT
        _SAFE_NAME_RE, which is the created input's title rule): unsafe is empty, `.`/`..`,
        hidden (leading `.`), over 200 UTF-8 bytes (filesystems cap names in bytes, not
        characters), containing `/`, a backslash, or any control/format/surrogate/private/
        unassigned character (unicodedata category C*, so `\\n` and `\\x00` never slip
        through). `_static`, `_next`, spaces and non-ASCII letters are fine: artifact-service
        publishes them. Manifest paths are split by `_path_verdict`."""
        return Projector._malformed_segment(segment) or Projector._skipped_segment(segment)

    @staticmethod
    def _malformed_segment(segment: str) -> bool:
        """A segment no contract-valid fact carries (the validator refuses all of these): empty,
        `.`/`..`, `/`, a backslash, or any C* character. One of these dead-letters the fact."""
        return (
            not segment
            or segment in (".", "..")
            or "/" in segment
            or "\\" in segment
            or any(unicodedata.category(ch).startswith("C") for ch in segment)
        )

    @staticmethod
    def _skipped_segment(segment: str) -> bool:
        """A segment the contract allows but the vault does not hold: hidden (a leading `.`:
        `.memlog.md`, `.well-known/`, `.git/`) or over 200 UTF-8 bytes. That FILE is not copied;
        the rest of the fact and its note still land, and the note names what stayed at the link."""
        return segment.startswith(".") or len(segment.encode("utf-8", "surrogatepass")) > _MAX_SEGMENT_BYTES

    @classmethod
    def _path_verdict(cls, path: str) -> str:
        """`ok` | `skip` (one hidden or over-long segment) | `malformed` (any malformed segment)."""
        segments = path.split("/")
        if any(cls._malformed_segment(seg) for seg in segments):
            return "malformed"
        if any(cls._skipped_segment(seg) for seg in segments):
            return "skip"
        return "ok"

    def prepare_published(
        self, envelope: dict[str, Any], *, record_holds: bool = True
    ) -> tuple[dict[str, Any] | None, PublishedPlan | None]:
        """Quick synchronous phase: (result, None) when the fact is settled
        without a fetch, else (None, plan). Touches state (dedupe, holds), never
        the network and never a vault file.

        record_holds=False is the backfill's dry run: the same decisions and
        the same result shapes, but no hold row is written (the detail says
        `dry run`)."""
        self.refresh_mapping()
        event_id = str(envelope.get("id"))
        if self.state.seen(event_id):
            return {"kind": "duplicate", "detail": "event already projected"}, None

        try:
            validate_envelope(envelope)
        except (ContractViolation, Exception) as exc:  # noqa: BLE001
            ref = self._hold_ref(
                "malformed", f"schema/invariant violation: {exc}", event_id, envelope, record_holds
            )
            return {
                "kind": "deadletter",
                "hold_kind": "malformed",
                "detail": f"malformed envelope dead-lettered ({ref}): {exc}",
            }, None

        data = envelope.get("data") or {}
        artifact = data.get("artifact") or {}
        files = artifact.get("files") or []
        slug = (data.get("project") or {}).get("slug")
        if not isinstance(slug, str):
            return {"kind": "error", "detail": "event has no project slug"}, None

        if slug not in self.writer.mapping:
            ref = self._hold_ref(
                "unmapped", f"slug {slug!r} has no explicit vault mapping", event_id, envelope, record_holds
            )
            return {
                "kind": "held",
                "slug": slug,
                "hold_kind": "unmapped",
                "detail": (
                    f"slug {slug!r} has no explicit vault mapping; held ({ref}), "
                    "never a guessed directory"
                ),
            }, None
        missing = self.writer.project_dir_missing(slug)
        if missing:
            ref = self._hold_ref("missing-target", missing, event_id, envelope, record_holds)
            if record_holds:
                log.warning("slug %r held: %s", slug, missing)
            return {
                "kind": "held",
                "slug": slug,
                "hold_kind": "missing-target",
                "detail": (
                    f"{missing}; held ({ref}), never a recreated shadow "
                    "directory — restore the dir or remap, then --hold-retry"
                ),
            }, None

        name = str(artifact.get("name"))
        # Pointer-only facts get a note and are never fetched, so only the name
        # (which becomes the note's file name) must be safe; manifest paths are
        # not written. Mapping and holds above apply to them like to bytes.
        pointer_reason = pointer_reason_for(artifact)
        bad = [name] if self._unsafe_segment(name) else []
        skipped: list[str] = []
        if pointer_reason is None:
            for item in files:
                path = str(item.get("path"))
                verdict = self._path_verdict(path)
                if verdict == "malformed":
                    bad.append(path)
                elif verdict == "skip":
                    skipped.append(path)
        if bad or (pointer_reason is None and not files):
            reason = "unsafe or empty path in the fact: " + ", ".join(repr(b) for b in bad[:3]) if bad else "fact has no files"
            ref = self._hold_ref("unsafe-path", reason, event_id, envelope, record_holds)
            return {
                "kind": "deadletter",
                "hold_kind": "unsafe-path",
                "detail": f"unsafe-path dead-lettered ({ref}): {reason}",
            }, None
        if pointer_reason is None and len(skipped) == len(files):
            # Nothing the vault holds: the fact is still findable through its note.
            pointer_reason = "every file is hidden or has an over-long name"

        url_date = artifact.get("url_date")
        if isinstance(url_date, str) and _DATE_RE.match(url_date):
            date_folder = url_date
        else:
            date_folder = event_date_folder(
                str((data.get("origin") or {}).get("published_at") or envelope.get("time") or ""), self.tz
            )
        plan = PublishedPlan(
            envelope=envelope,
            event_id=event_id,
            artifact_id=str(artifact.get("artifact_id")),
            slug=slug,
            name=name,
            date_folder=date_folder,
            manifest_sha256=str(artifact.get("manifest_sha256")),
            files=[] if pointer_reason is not None else [
                PublishedFile(
                    path=str(item["path"]),
                    sha256=str(item["sha256"]),
                    bytes=int(item["bytes"]),
                    url=(
                        private_locator(slug, name, str(item["path"]))
                        if artifact.get("host") == PRIVATE_HOST
                        else object_url(self.projects_base_url, slug, str(url_date or date_folder), name, str(item["path"]))
                    ),
                )
                for item in files
                if str(item["path"]) not in skipped
            ],
            title=str(artifact.get("title") or name),
            kind=str(artifact.get("kind") or ""),
            host=str(artifact.get("host") or ""),
            entry_url=artifact.get("entry_url") if isinstance(artifact.get("entry_url"), str) else None,
            pointer_reason=pointer_reason,
            skipped=skipped,
        )
        return None, plan

    def fetch_published(self, plan: PublishedPlan) -> FetchOutcome:
        """Fetch + verify every file. Pure with respect to state and the vault
        (safe in a worker thread): nothing of the fact is written until ALL of
        it matched the manifest's length and sha256."""
        blobs: list[bytes] = []
        for item in plan.files:
            try:
                blob = self.fetcher.fetch(item.url, item.bytes + 1)
            except FetchError as exc:
                return FetchOutcome(ok=False, permanent=exc.permanent, reason=f"{item.path}: {exc}")
            if len(blob) != item.bytes:
                return FetchOutcome(
                    ok=False, permanent=True,
                    reason=f"{item.path}: length {len(blob)}{'+' if len(blob) > item.bytes else ''} != declared {item.bytes}",
                )
            if sha256_bytes(blob) != item.sha256:
                return FetchOutcome(ok=False, permanent=True, reason=f"{item.path}: sha256 differs from the fact")
            blobs.append(blob)
        return FetchOutcome(ok=True, blobs=blobs)

    def commit_published(self, plan: PublishedPlan, outcome: FetchOutcome) -> dict[str, Any]:
        """Synchronous phase: record a permanent mismatch as a hold, or write
        every file (idempotent per file) and then record the one row."""
        if not outcome.ok:
            if outcome.permanent:
                hold_id = self._published_hold("fetch-mismatch", outcome.reason, plan.event_id, plan.envelope)
                log.warning("published %s held fetch-mismatch: %s", plan.event_id, outcome.reason)
                return {
                    "kind": "held",
                    "slug": plan.slug,
                    "hold_kind": "fetch-mismatch",
                    "detail": f"{outcome.reason}; nothing written, held ({hold_id[:8]}…)",
                }
            return {"kind": "error", "detail": f"fetch failed (retry): {outcome.reason}"}

        project_parts = Path(self.writer.mapping[plan.slug]).parts
        date_dir = self.writer.project_dir_for(plan.slug) / plan.date_folder
        # One artifact, one folder: the token of a deterministic sibling folder is the artifact,
        # so every republish of a location lands in the same place.
        token = plan.artifact_id.replace("-", "")
        folder = date_dir / plan.name
        owners = self.state.folder_owners(str(folder))
        if owners and plan.artifact_id not in owners:
            # Another artifact (two slugs mapped to one project folder, same name and day)
            # already owns <name>/: never merge two artifacts' files into one folder.
            folder = date_dir / f"{plan.name}-{token[:8]}"
        subst_from = len(project_parts) + 1  # the artifact folder is the first sibling-able component
        counts: dict[str, int] = {}
        folder_path: Path | None = None
        written: list[tuple[Path, PublishedFile, str]] = []
        for item, blob in zip(plan.files, outcome.blobs):
            target = folder.joinpath(*item.path.split("/"))
            owned = self.state.owned_file(str(target))
            owned_sha = owned["sha256"] if owned and owned["artifact_id"] == plan.artifact_id else None
            if owned is None:
                owned_sha = self._adopt_stale_primary(plan, folder, target, item)
            try:
                write, actual = self.writer.write(
                    path=target,
                    data=blob,
                    sha=item.sha256,
                    subst_from=subst_from,
                    subst_token=token,
                    owned_sha=owned_sha,
                )
            except MappingError as exc:
                return {"kind": "error", "detail": f"vault write refused: {exc}"}
            counts[write] = counts.get(write, 0) + 1
            if folder_path is None:
                folder_path = actual
                for _ in item.path.split("/"):
                    folder_path = folder_path.parent
            written.append((actual, item, write))
        if folder_path is not None:
            for actual, item, write in written:
                if write == "edited":
                    continue  # the row keeps the bytes the sink wrote; the edit stays as it is
                self.state.own_file(
                    vault_path=str(actual), artifact_id=plan.artifact_id, folder=str(folder_path),
                    rel=str(actual.relative_to(folder_path)), sha256=item.sha256,
                )
            # A republish's manifest may drop files: the sink's own untouched copies of them go
            # (the bucket no longer serves them either); an edited one stays, no longer ours.
            keep = {str(actual) for actual, _item, _write in written}
            for row in self.state.owned_files_in(str(folder_path), plan.artifact_id):
                if row["vault_path"] in keep:
                    continue
                gone = self.writer.remove_if_untouched(Path(row["vault_path"]), row["sha256"], keep=folder_path)
                self.state.disown_file(row["vault_path"])
                counts[f"dropped-{gone}"] = counts.get(f"dropped-{gone}", 0) + 1
        # The pointer note goes after every file and before the row; each write is
        # idempotent, so a crash anywhere replays to the same paths.
        note = pointer_note(plan, folder_path.name if folder_path is not None else None)
        try:
            write, note_path = self._write_note(date_dir, plan, note)
        except MappingError as exc:
            return {"kind": "error", "detail": f"vault write refused: {exc}"}
        counts[write] = counts.get(write, 0) + 1
        self.state.record(
            {
                "event_id": plan.event_id,
                "artifact_id": plan.artifact_id,
                "revision": 1,
                "project_slug": plan.slug,
                "vault_path": str(folder_path if folder_path is not None else note_path),
                "projected_at": _now(),
            }
        )
        summary = ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
        if counts.get("written") or counts.get("replaced"):
            kind = "written"
        else:
            kind = "kept-new" if counts.get("kept-new") else "identical"
        note_rel = note_path.relative_to(self.writer.root)
        if folder_path is None:
            where = f"pointer note at {note_rel}"
        else:
            where = f"{len(plan.files)} files at {folder_path.relative_to(self.writer.root)} + note {note_rel}"
        if plan.skipped:
            where += f"; not copied: {len(plan.skipped)} hidden/over-long path(s) ({', '.join(x[:40] for x in plan.skipped[:3])})"
        return {"kind": "projected", "detail": f"{kind}: {where} ({summary})", "write": kind}

    def _adopt_stale_primary(self, plan: PublishedPlan, folder: Path, target: Path, item: PublishedFile) -> str | None:
        """DW-37 self-heal. A file the sink wrote before ownership rows existed has no row, so a republish
        never took it over: the new bytes landed in a `-<sha8>` sibling, and the next republish replaced
        that sibling and left the stale primary beside it forever. When this artifact already owns such a
        sibling for the same path, and the primary holds bytes one of THIS artifact's own earlier facts
        listed for it (the sink's own copy, not a hand edit), record the primary as owned with those bytes
        and return them: the write below then replaces it in place and the sibling goes with the manifest
        sweep. None (nothing adopted) in every other case, and when no history source is configured."""
        if self.history is None:
            return None
        existing = self.writer.read_existing(target)
        if existing is None or sha256_bytes(existing) == item.sha256:
            return None
        head, _, leaf = item.path.rpartition("/")
        stem, suffix = Path(leaf).stem, Path(leaf).suffix
        sibling = re.compile(rf"^{re.escape(stem)}-[0-9a-f]{{8}}{re.escape(suffix)}$")
        owns_sibling = any(
            (row["rel"].rpartition("/")[0] == head) and sibling.match(row["rel"].rpartition("/")[2])
            for row in self.state.owned_files_in(str(folder), plan.artifact_id)
        )
        if not owns_sibling:
            return None
        try:
            known = self.history(plan.artifact_id).get(item.path) or {}
        except Exception as exc:  # noqa: BLE001  (a source error means: behave as before, never fail the fact)
            log.warning("sha history of %s unavailable (%s): %s", plan.artifact_id, type(exc).__name__, exc)
            return None
        have = sha256_bytes(existing)
        if have not in known:
            return None  # not a revision this artifact ever published: a hand edit, left alone
        self.state.own_file(
            vault_path=str(target), artifact_id=plan.artifact_id, folder=str(folder), rel=item.path, sha256=have
        )
        return have

    def _write_note(self, date_dir: Path, plan: PublishedPlan, note: bytes) -> tuple[str, Path]:
        """Write the pointer note, unless this location's note is already there.

        The vault is an Obsidian tree: a plugin rewrites every new note's
        frontmatter within seconds (unquotes values, adds `pipeline-status`), so
        byte identity cannot recognise our own earlier note. A file at
        `<name>.md`, or at the deterministic sibling this note would take, that
        is a pointer note (`artifact: pointer`) for the same artifact_id is that
        note: it is kept as is (`identical`), never duplicated as a `-<sha8>`
        sibling and never a suffix-collision error loop.
        """
        sha = sha256_bytes(note)
        target = date_dir / f"{plan.name}.md"
        for candidate in (target, date_dir / f"{plan.name}-{sha[:8]}.md"):
            existing = self.writer.read_existing(candidate)
            if existing is not None and pointer_note_identity(existing) == plan.artifact_id:
                return "identical", candidate
        return self.writer.write(path=target, data=note, sha=sha)

    def _handle_created(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """Project one artifact.created event (the original input; behavior unchanged)."""
        self.refresh_mapping()
        if envelope.get("type") != ARTIFACT_TYPE:
            return {"kind": "ignored", "detail": f"foreign type {envelope.get('type')!r}"}
        event_id = str(envelope.get("id"))
        if self.state.seen(event_id):
            return {"kind": "duplicate", "detail": "event already projected"}

        # Canonical FULL schema + invariants BEFORE any store read or write.
        try:
            validate_envelope(envelope)
        except (ContractViolation, Exception) as exc:  # noqa: BLE001
            hold_id = self.state.add_hold(
                kind="malformed",
                reason=f"schema/invariant violation: {exc}",
                event_id=event_id,
                envelope=envelope,
            )
            return {
                "kind": "deadletter",
                "detail": f"malformed envelope dead-lettered ({hold_id[:8]}…): {exc}",
            }

        data = envelope.get("data") or {}
        project = data.get("project") or {}
        artifact = data.get("artifact") or {}
        slug = project.get("slug")
        if not isinstance(slug, str):
            return {"kind": "error", "detail": "event has no project slug"}
        if slug not in self.writer.mapping:
            hold_id = self.state.add_hold(
                kind="unmapped",
                reason=f"slug {slug!r} has no explicit vault mapping",
                event_id=event_id,
                envelope=envelope,
            )
            return {
                "kind": "held",
                "slug": slug,
                "hold_kind": "unmapped",
                "detail": (
                    f"slug {slug!r} has no explicit vault mapping; held ({hold_id[:8]}…), "
                    "never a guessed directory"
                ),
            }
        missing = self.writer.project_dir_missing(slug)
        if missing:
            hold_id = self.state.add_hold(
                kind="missing-target",
                reason=missing,
                event_id=event_id,
                envelope=envelope,
            )
            log.warning("slug %r held: %s", slug, missing)
            return {
                "kind": "held",
                "slug": slug,
                "hold_kind": "missing-target",
                "detail": (
                    f"{missing}; held ({hold_id[:8]}…), never a recreated shadow "
                    "directory — restore the dir or remap, then --hold-retry"
                ),
            }

        # Source blob: read + verify digest and declared length BEFORE writes.
        try:
            payload = get_blob(self.store_root, str(artifact.get("content", {}).get("ref", "")))
        except StoreError as exc:
            return {"kind": "error", "detail": f"source blob unreadable (retry): {exc}"}
        if sha256_bytes(payload) != artifact.get("sha256"):
            return {"kind": "error", "detail": "artifact sha mismatch against blob"}
        if artifact.get("bytes") is not None and int(str(artifact.get("bytes"))) != len(payload):
            return {
                "kind": "error",
                "detail": f"declared bytes {artifact.get('bytes')} != actual {len(payload)}",
            }

        # Render blob (when declared): read + verify BEFORE any write, so a
        # missing render cannot leave a half pair; a missing render is a
        # retryable error, never a 'projected'.
        render_payload: bytes | None = None
        render_media: str | None = None
        render_sha: str | None = None
        render = artifact.get("render")
        if isinstance(render, dict) and isinstance(render.get("content"), dict):
            try:
                render_payload = get_blob(self.store_root, str(render["content"].get("ref", "")))
            except StoreError as exc:
                return {"kind": "error", "detail": f"render blob unreadable (retry): {exc}"}
            if sha256_bytes(render_payload) != render.get("sha256"):
                return {"kind": "error", "detail": "render sha mismatch against blob"}
            if render.get("bytes") is not None and int(str(render.get("bytes"))) != len(render_payload):
                return {
                    "kind": "error",
                    "detail": f"render declared bytes {render.get('bytes')} != actual {len(render_payload)}",
                }
            render_media = str(render.get("media_type") or "")
            render_sha = str(render.get("sha256") or "")

        date_value = str(
            (data.get("origin") or {}).get("created_at") or envelope.get("time") or ""
        )
        date_folder = event_date_folder(date_value, self.tz)
        title = str(artifact.get("title") or "artifact")
        try:
            base = self.writer.destination(slug=slug, date_folder=date_folder, title=title)
            outcome, actual_path = self.writer.write(
                path=base, data=payload, sha=str(artifact.get("sha256"))
            )
        except MappingError as exc:
            # Symlink on the path, unwritable component, suffix collision:
            # operator-visible error; Runtime naks for redelivery.
            return {"kind": "error", "detail": f"vault write refused: {exc}"}

        render_outcome = None
        render_actual = None
        if render_payload is not None:
            try:
                render_path = self.writer.destination(
                    slug=slug, date_folder=date_folder, title=title,
                    render=True, render_media_type=render_media,
                )
                render_outcome, render_actual = self.writer.write(
                    path=render_path, data=render_payload, sha=render_sha or ""
                )
            except MappingError as exc:
                return {"kind": "error", "detail": f"vault render write refused: {exc}"}

        # Record the ACTUAL chosen path (post-suffix) for this event.
        self.state.record(
            {
                "event_id": event_id,
                "artifact_id": str(artifact.get("artifact_id")),
                "revision": int(artifact.get("revision") or 1),
                "project_slug": slug,
                "vault_path": str(actual_path),
                "projected_at": _now(),
            }
        )
        detail = f"{outcome} at {actual_path.relative_to(self.writer.root)}"
        if render_outcome:
            detail += f" (render {render_outcome} at {render_actual.relative_to(self.writer.root)})"
        return {"kind": "projected", "detail": detail, "write": outcome}

    # ── resolution (resolver.py decides; this applies) ─────────────────────

    def current_hold_kind(self, slug: str) -> str | None:
        """What the resolver must answer for this slug NOW (None: nothing, it maps live)."""
        if slug not in self.writer.mapping:
            return "unmapped"
        return "missing-target" if self.writer.project_dir_missing(slug) else None

    def decide(self, slug: str, hold_kind: str, *, registry: dict | None, use_jev: bool = True,
               known_fingerprint: str | None = None) -> resolver.Decision:
        return resolver.decide(
            slug, hold_kind,
            vault_root=self.writer.root,
            mapping=dict(self.writer.mapping),
            registry=registry,
            projects_dir=_env("ARTIFACT_VAULT_PROJECTS_DIR", "Projects"),
            min_confidence=float(_env("ARTIFACT_VAULT_RESOLVE_MIN_CONFIDENCE", "0.65")),
            agree_confidence=float(_env("ARTIFACT_VAULT_RESOLVE_AGREE_CONFIDENCE", "0.4")),
            use_jev=use_jev,
            jev_url=_env("JEV_URL", resolver.DEFAULT_JEV_URL),
            known_fingerprint=known_fingerprint,
            exclude=(self.default_landing,),
        )

    def default_landing_decision(self, decision: resolver.Decision, *, registry: dict | None) -> resolver.Decision | None:
        """The operator-free answer for an unmapped slug the resolver could not place: a folder of
        its own under the default landing (`Inbox/Artifacts/<slug>`; the mapping file's `$default`
        key moves the root). Recorded as an ordinary resolution, so `--move-folder` carries the
        folder (and, without `--no-remap`, the slug) to its real home later. Never offered while a
        registered relative still has no folder (it is re-asked when that one lands), while the
        registry or the model is unreachable (transient), or for any hold kind but unmapped."""
        if decision.hold_kind != "unmapped" or decision.action not in ("hold", "skip"):
            return None
        if decision.waiting_on or resolver.is_transient(decision, registry):
            return None
        target = f"{self.default_landing}/{resolver.safe_dir_name(decision.slug)}"
        return resolver.Decision(
            decision.slug, decision.hold_kind, "create", target, None, "default-landing",
            f"no project folder for {decision.slug!r}: landing in {target} "
            f"(was: {decision.reason}); move it later with --move-folder",
            decision.candidates, decision.fingerprint, decision.jev,
        )

    def known_hold_fingerprint(self, slug: str, *, force: bool = False) -> str | None:
        """The fingerprint of the last REAL Jev hold; transient holds are always re-asked."""
        if force:
            return None
        last = self.state.last_resolution(slug)
        if last and last["action"] == "hold" and last["decider"] == "jev":
            return last["fingerprint"]
        return None

    def write_mapping(self, slug: str, target: str, *, keep_live: bool = False) -> None:
        """Read-modify-write the mapping file under an flock (every writer uses this).

        keep_live: refuse to move a slug whose CURRENT mapping points at a
        usable directory (the resolver never remaps a working slug).
        """
        if self.mapping_path is None:
            raise MappingError("no mapping file configured; cannot record a mapping")
        import fcntl

        real = Path(os.path.realpath(self.mapping_path))
        real.parent.mkdir(parents=True, exist_ok=True)
        lock_path = real.with_name(f".{real.name}.lock")
        with open(lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            raw: dict[str, Any] = json.loads(real.read_text()) if real.exists() else {}
            existing = raw.get(slug)
            if keep_live and isinstance(existing, str) and existing != target:
                cur = self.writer.root / existing
                if cur.is_dir() and not cur.is_symlink():
                    raise MappingError(f"{slug!r} already maps to live {existing!r}; not remapping")
            raw[slug] = target
            candidate = {k: v for k, v in raw.items() if not str(k).startswith("$")}
            tmp = real.with_name(f".{real.name}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_text(json.dumps(raw, indent=2) + "\n")
            try:
                validated = load_mapping(str(tmp))  # startup rules, before it goes live
                if validated != candidate:
                    raise MappingError("mapping changed shape during validation")
                os.replace(tmp, real)
            finally:
                tmp.unlink(missing_ok=True)
        self.writer.mapping = validated
        self._mapping_stamp = self._stamp()

    def prepare_decision(self, decision: resolver.Decision) -> dict[str, Any]:
        """mkdir (create) + mapping write. Re-projection is separate (reproject*)."""
        if decision.action not in ("map", "create") or not decision.target:
            return {"applied": False, "detail": decision.reason}
        target = decision.target
        parts = Path(target).parts
        if target.startswith(("/", "\\")) or ".." in parts or any(x.startswith(".") for x in parts):
            return {"applied": False, "detail": f"unsafe target {target!r}"}
        path = self.writer.root / target
        made = False
        if decision.action == "create":
            parent = path.parent
            if decision.decider == "default-landing" and not parent.exists() and self._make_landing_root(parent):
                pass  # the landing root is the sink's own folder: it may create it
            if not parent.is_dir() or parent.is_symlink():
                return {"applied": False, "detail": f"cannot create {target}: parent missing"}
            try:
                os.mkdir(path, 0o755)
                made = True
            except FileExistsError:
                pass
        if path.is_symlink() or not path.is_dir():
            return {"applied": False, "detail": f"{target} is not a usable directory"}
        try:
            self.write_mapping(decision.slug, target, keep_live=True)
        except (MappingError, OSError, ValueError) as exc:
            if made:
                try:
                    os.rmdir(path)  # never leave an orphan folder behind a failed mapping
                except OSError:
                    pass
            return {"applied": False, "detail": f"mapping write refused: {exc}"}
        return {"applied": True, "target": target, "created": made}

    def _make_landing_root(self, root: Path) -> bool:
        """mkdir -p the default landing root, refusing any symlink or non-directory on the way."""
        try:
            rel = root.relative_to(self.writer.root)
        except ValueError:
            return False
        cur = self.writer.root
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return False
            if not cur.exists():
                try:
                    os.mkdir(cur, 0o755)
                except OSError:
                    return False
            elif not cur.is_dir():
                return False
        return True

    def settle_hold(self, hold_id: str, result: dict[str, Any], meta: dict[str, Any]) -> None:
        """After re-handling a held envelope: resolve the original hold when the
        fact projected, or when it moved to a DIFFERENT durable terminal state
        (another hold kind, or a deadletter), so one fact never keeps two
        unresolved holds and a mapped slug stops being rescheduled. A result
        that lands in the same hold (same kind, same id) leaves it unresolved."""
        if result["kind"] in ("projected", "duplicate"):
            self.state.resolve_hold(hold_id, meta)
            return
        if result["kind"] not in ("held", "deadletter"):
            return
        new_kind = result.get("hold_kind")
        if new_kind and new_kind != self.state.hold_kind(hold_id):
            self.state.resolve_hold(hold_id, {"superseded_by": new_kind})

    def planned_cost(self, envelope: dict[str, Any]) -> tuple[int, int]:
        """Planned vault (files, bytes) of re-handling this envelope, from the envelope alone (no
        fetch, no state): a published fact is the files the vault will hold plus its note, a
        pointer-only or all-hidden fact is its note, a created fact is its source (+ render) and
        its note. The same units as backfill.plan_cost."""
        data = envelope.get("data") or {}
        artifact = data.get("artifact") or {}
        try:
            if envelope.get("type") == PUBLISHED_TYPE:
                if pointer_reason_for(artifact) is not None:
                    return 1, 0
                kept = [f for f in (artifact.get("files") or [])
                        if self._path_verdict(str(f.get("path"))) == "ok"]
                if not kept:
                    return 1, 0
                return len(kept) + 1, sum(int(f.get("bytes") or 0) for f in kept)
            render = artifact.get("render") if isinstance(artifact.get("render"), dict) else {}
            return (3 if render else 2), int(artifact.get("bytes") or 0) + int(render.get("bytes") or 0)
        except (TypeError, ValueError):
            return 1, 0

    def reproject_iter(self, slug: str, meta: dict[str, Any], budget: "backfill_mod.Budget | None" = None):
        """Re-handle every unresolved resolvable hold of slug, within `budget` when given (the one
        backfill limiter: planned files, planned bytes, files per second). A hold the budget
        refuses stays held and unresolved; the next pass takes it. Yields each result."""
        for hold_id in self.state.held_for_slug(slug):
            envelope = self.state.hold_envelope(hold_id) or {}
            if budget is not None:
                files, size = self.planned_cost(envelope)
                if not budget.admit(files, size):
                    return
                budget.pace(files)
                budget.charge(files, size)
            result = self.handle(envelope)
            self.settle_hold(hold_id, result, meta)
            yield result

    async def reproject_aiter(self, slug: str, meta: dict[str, Any], budget: "backfill_mod.Budget | None" = None):
        """reproject_iter for the event loop: a published hold's fetch runs in a thread, and the
        budget's pacing sleeps on the loop, never blocking NATS acks."""
        for hold_id in self.state.held_for_slug(slug):
            envelope = self.state.hold_envelope(hold_id) or {}
            if budget is not None:
                files, size = self.planned_cost(envelope)
                if not budget.admit(files, size):
                    return
                wait = budget.delay(files)
                if wait > 0:
                    await asyncio.sleep(wait)
                budget.charge(files, size)
            result = await self.handle_async(envelope)
            self.settle_hold(hold_id, result, meta)
            yield result

    @staticmethod
    def _tally(results) -> dict[str, int]:
        out = {"projected": 0, "still_held": 0, "errors": 0}
        for r in results:
            if r["kind"] in ("projected", "duplicate"):
                out["projected"] += 1
            elif r["kind"] == "held":
                out["still_held"] += 1
            else:
                out["errors"] += 1
        return out

    def apply_decision(self, decision: resolver.Decision,
                       budget: "backfill_mod.Budget | None" = None) -> dict[str, Any]:
        """Synchronous apply (CLI, tests): prepare, then re-project held envelopes within `budget`."""
        prep = self.prepare_decision(decision)
        if not prep.get("applied"):
            return prep
        meta = {"resolved_by": "resolver", "target": prep["target"],
                "decider": decision.decider, "confidence": decision.confidence}
        counts = self._tally(self.reproject_iter(decision.slug, meta, budget))
        log.info("resolved %r -> %s (%s, %s): %s", decision.slug, prep["target"],
                 decision.decider, decision.confidence, counts)
        return {**prep, **counts}

    def resolve(self, slug: str, *, registry: dict | None, apply: bool,
                use_jev: bool = True, force: bool = False,
                budget: "backfill_mod.Budget | None" = None) -> dict[str, Any]:
        """Decide (skipping an unchanged real Jev hold) and optionally apply."""
        kind = self.current_hold_kind(slug)
        if kind is None:
            # Already mapped to a live folder: leftovers only need re-projection.
            counts = self._tally(self.reproject_iter(
                slug, {"resolved_by": "mapping", "target": self.writer.mapping[slug]}, budget)) if apply else None
            return {"slug": slug, "action": "reproject", "target": self.writer.mapping[slug], "outcome": counts}
        decision = self.decide(slug, kind, registry=registry, use_jev=use_jev,
                               known_fingerprint=self.known_hold_fingerprint(slug, force=force))
        landing = self.default_landing_decision(decision, registry=registry)
        if landing is not None:
            decision = landing
        return self.finish_resolution(decision, apply=apply, budget=budget)

    def finish_resolution(self, decision: resolver.Decision, *, apply: bool,
                          budget: "backfill_mod.Budget | None" = None) -> dict[str, Any]:
        if decision.action == "skip":
            return {"slug": decision.slug, "action": "skip", "detail": decision.reason}
        outcome = self.apply_decision(decision, budget) if apply else None
        self.state.record_resolution(decision.to_json(), applied=bool(outcome and outcome.get("applied")),
                                     outcome=outcome)
        return {**decision.to_json(), "outcome": outcome}


def _related(a: str, b: str, registry: dict | None) -> bool:
    """Registry relatives: nested repos either way, or a renamed_from link."""
    reg = registry or {}
    ea, eb = reg.get(a), reg.get(b)
    if ea is None:
        return True  # an unregistered slug may be any project's old name: re-ask it
    if eb is None:
        return False
    ra, rb = ea.get("repo_path"), eb.get("repo_path")
    if isinstance(ra, str) and isinstance(rb, str) and ra and rb:
        pa, pb = Path(ra), Path(rb)
        if pa in pb.parents or pb in pa.parents:
            return True
    for x, y in ((ea, b), (eb, a)):
        rf = x.get("renamed_from")
        for item in rf if isinstance(rf, list) else [rf]:
            if isinstance(item, dict) and item.get("project_id") == y:
                return True
    return False


class Runtime:
    def __init__(self, projector: Projector, *, resolve_mode: str = "auto"):
        self.projector = projector
        self._nc: Any = None
        self._js: Any = None
        self._subs: dict[str, Any] = {}  # input name -> pull subscription
        self.once_idle_s = 4.0  # --once: idle this long on an input means its backlog is drained
        self._stop = asyncio.Event()
        # auto: decide + apply; advise: decide + record only; off: nothing.
        self.resolve_mode = resolve_mode
        self._resolving: set[str] = set()
        self._resolve_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._last_hold_at: dict[str, float] = {}
        self._transient_retries: dict[str, int] = {}  # slug -> retries spent on a model/registry outage

    def schedule_resolution(self, slug: str) -> None:
        """Event-driven: a resolvable hold asks the resolver once per slug at a time."""
        if self.resolve_mode == "off" or slug in self._resolving:
            return
        # A slug the resolver just held is not re-examined on every further
        # artifact; the cooldown bounds evidence scans (git logs) per slug.
        cooldown = float(_env("ARTIFACT_VAULT_RESOLVE_COOLDOWN_S", "900"))
        last = self._last_hold_at.get(slug)
        if last is not None and time.monotonic() - last < cooldown:
            return
        self._resolving.add(slug)
        task = asyncio.get_running_loop().create_task(self._resolve(slug))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def new_budget(self) -> "backfill_mod.Budget":
        """A fresh per-pass vault-write budget: the backfill defaults (500 planned files, 256 MiB,
        10 files/s), overridable by ARTIFACT_VAULT_REPROJECT_{MAX_FILES,MAX_BYTES,RATE}."""
        return backfill_mod.Budget(
            int(_env("ARTIFACT_VAULT_REPROJECT_MAX_FILES", str(backfill_mod.DEFAULT_MAX_FILES))),
            int(_env("ARTIFACT_VAULT_REPROJECT_MAX_BYTES", str(backfill_mod.DEFAULT_MAX_BYTES))),
            float(_env("ARTIFACT_VAULT_REPROJECT_RATE", str(backfill_mod.DEFAULT_RATE))),
        )

    async def _reproject(self, slug: str, meta: dict[str, Any]) -> dict[str, int]:
        """Re-projection under the one budget (caps + pacing), yielding to the loop (NATS acks,
        SIGTERM) every 20 holds. A pass the caps stopped leaves the rest held and schedules the
        next pass of this slug (`ARTIFACT_VAULT_REPROJECT_CONTINUE_S`, default 60 s)."""
        results = []
        i = 0
        budget = self.new_budget()
        async for result in self.projector.reproject_aiter(slug, meta, budget):
            results.append(result)
            if i % 20 == 19:
                await asyncio.sleep(0)
                if self._stop.is_set():
                    break  # resumable: the slug maps live, so the next start re-projects
            i += 1
        if budget.stopped_by and not self._stop.is_set():
            log.info("re-projection of %r stopped by %s after %d files; the rest stays held for the next pass",
                     slug, budget.stopped_by, budget.files)
            self._schedule_continuation(slug)
        return Projector._tally(results)

    def _schedule_continuation(self, slug: str) -> None:
        delay = float(_env("ARTIFACT_VAULT_REPROJECT_CONTINUE_S", "60"))

        def again() -> None:
            self._last_hold_at.pop(slug, None)
            self.schedule_resolution(slug)

        asyncio.get_running_loop().call_later(delay, again)

    def _schedule_transient_retry(self, slug: str) -> None:
        """Ask again after a hold that was only an outage (model or registry unreachable). Without this
        a project's one artifact stays held until its next artifact or a restart. Bounded: the cooldown
        doubles per retry, `ARTIFACT_VAULT_RESOLVE_RETRIES` (default 6) in all."""
        spent = self._transient_retries.get(slug, 0)
        if spent >= int(_env("ARTIFACT_VAULT_RESOLVE_RETRIES", "6")):
            log.warning("resolution %r: still unreachable after %d retries; held until its next artifact", slug, spent)
            return
        self._transient_retries[slug] = spent + 1
        delay = float(_env("ARTIFACT_VAULT_RESOLVE_COOLDOWN_S", "900")) * 2 ** spent

        def again() -> None:
            self._last_hold_at.pop(slug, None)
            self.schedule_resolution(slug)

        asyncio.get_running_loop().call_later(delay, again)

    async def _resolve(self, slug: str) -> None:
        applied = False
        try:
            async with self._resolve_lock:  # FIFO: parents (scheduled first) land first
                proj = self.projector
                proj.refresh_mapping()
                kind = proj.current_hold_kind(slug)
                if kind is None:
                    counts = await self._reproject(
                        slug, {"resolved_by": "mapping", "target": proj.writer.mapping[slug]})
                    log.info("re-projected leftover holds of mapped %r: %s", slug, counts)
                    applied = True
                    return
                registry = await asyncio.to_thread(
                    resolver.fetch_registry, _env("ARTIFACT_VAULT_REGISTRY_URL", resolver.DEFAULT_REGISTRY_URL)
                )
                decision = await asyncio.to_thread(
                    proj.decide, slug, kind, registry=registry,
                    known_fingerprint=proj.known_hold_fingerprint(slug),
                )
                if self.resolve_mode == "auto":
                    landing = proj.default_landing_decision(decision, registry=registry)
                    if landing is not None:
                        decision = landing
                if decision.action == "skip":
                    return
                outcome = None
                if self.resolve_mode == "auto" and decision.action in ("map", "create"):
                    outcome = proj.prepare_decision(decision)
                    applied = bool(outcome.get("applied"))
                proj.state.record_resolution(decision.to_json(), applied=applied, outcome=outcome)
                log.info("resolution %r: %s %s (%s, %s) — %s%s", slug, decision.action, decision.target,
                         decision.decider, decision.confidence, decision.reason,
                         "" if applied or outcome is None else f" [not applied: {outcome.get('detail')}]")
                if decision.action == "hold" and resolver.is_transient(decision, registry):
                    self._schedule_transient_retry(slug)
                else:
                    self._transient_retries.pop(slug, None)
                if applied:
                    meta = {"resolved_by": "resolver", "target": decision.target,
                            "decider": decision.decider, "confidence": decision.confidence}
                    counts = await self._reproject(slug, meta)
                    log.info("resolution %r re-projected: %s", slug, counts)
                    # Relatives held while this slug had no folder may now have one.
                    for other in proj.state.held_slugs():
                        if other != slug and _related(other, slug, registry):
                            self._last_hold_at.pop(other, None)
                            self.schedule_resolution(other)  # no-op if already queued
        except Exception:  # noqa: BLE001 - a resolver failure must not stop projection
            log.exception("resolution for %r failed; artifacts stay held", slug)
        finally:
            if applied:
                self._last_hold_at.pop(slug, None)
            else:
                self._last_hold_at[slug] = time.monotonic()
            self._resolving.discard(slug)

    def schedule_all_held(self) -> None:
        held = self.projector.state.held_slugs()
        if not held or self.resolve_mode == "off":
            return
        registry = resolver.fetch_registry(_env("ARTIFACT_VAULT_REGISTRY_URL", resolver.DEFAULT_REGISTRY_URL))
        for slug in resolver.order_slugs(list(held), registry):
            self.schedule_resolution(slug)

    async def connect(
        self,
        nats_url: str,
        durable: str,
        *,
        backfill: bool = False,
        inputs: tuple[str, ...] = ALL_INPUTS,
        published_durable: str = DEFAULT_PUBLISHED_DURABLE,
    ) -> None:
        self._nc = await nats.connect(
            nats_url,
            name=f"bloodbank-{durable}",
            connect_timeout=5,
            max_reconnect_attempts=-1,
            reconnect_time_wait=2,
        )
        self._js = self._nc.jetstream()
        if "created" in inputs:
            self._subs["created"] = await self._subscribe(
                PROJECTOR_SUBJECT, durable, backfill=backfill, ack_wait=30,
                description="Project artifact vault projector",
            )
        if "published" in inputs:
            # A fetch can take a while (several files, 30 s timeout each): a long ack_wait.
            self._subs["published"] = await self._subscribe(
                PUBLISHED_SUBJECT, published_durable, backfill=backfill, ack_wait=300,
                description="Project artifact vault projector (published fact)",
            )
        if not self._subs:
            raise ValueError(f"no enabled input among {ALL_INPUTS}")

    async def _subscribe(self, subject: str, durable: str, *, backfill: bool, ack_wait: int, description: str) -> Any:
        try:
            await self._js.consumer_info(EVENTS_STREAM, durable)
            existing = True
        except Exception:  # noqa: BLE001
            existing = False
        config = None
        if not existing:
            config = ConsumerConfig(
                durable_name=durable,
                description=description,
                deliver_policy=DeliverPolicy.ALL if backfill else DeliverPolicy.NEW,
                ack_policy=AckPolicy.EXPLICIT,
                ack_wait=ack_wait,
                max_deliver=MAX_DELIVER,
                filter_subject=subject,
                max_waiting=1,
                max_ack_pending=32,
            )
        return await self._js.pull_subscribe(subject, durable=durable, stream=EVENTS_STREAM, config=config)

    async def _handle(self, msg: Msg) -> None:
        try:
            envelope = json.loads(msg.data.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            log.warning("malformed message: %s; acking (undecodable)", exc)
            await msg.ack()
            return
        if not isinstance(envelope, dict):
            await msg.ack()
            return
        pair = (msg.subject, envelope.get("type"))
        if pair not in ((PROJECTOR_SUBJECT, ARTIFACT_TYPE), (PUBLISHED_SUBJECT, PUBLISHED_TYPE)):
            log.warning("subject/type mismatch on %s: %r; acking foreign", msg.subject, envelope.get("type"))
            await msg.ack()
            return
        try:
            if pair[1] == PUBLISHED_TYPE:
                result = await self.projector.handle_async(envelope)
            else:
                result = self.projector.handle(envelope)
        except Exception as exc:  # noqa: BLE001 - per-message containment
            log.exception("projection crashed for %s; nak", envelope.get("id"))
            if pair[1] == PUBLISHED_TYPE:
                await self._retry_published(msg, envelope, f"projection crashed: {type(exc).__name__}")
            else:
                await msg.nak(delay=5)
            return
        log.info("projection kind=%s :: %s", result["kind"], result["detail"])
        if result["kind"] == "held" and result.get("hold_kind") in RESOLVABLE_HOLDS:
            self.schedule_resolution(result["slug"])
        # held (unmapped, fetch-mismatch), deadletter (malformed, unsafe-path)
        # and projected (files and/or pointer note) are durable terminal
        # states -> ack (their outcome is durably recorded in the holds
        # table with an explicit CLI). errors (missing blob, digest
        # mismatch, transient store or fetch failure) nak for redelivery — they
        # survive idle periods and restarts; JetStream max_deliver stops
        # the rotation, but unlike a DLQ fantasy it does NOT move the
        # message anywhere: after exhaustion the operator reads --status
        # (nonzero exit) and --holds, which is why both exist.
        if result["kind"] == "error":
            if pair[1] == PUBLISHED_TYPE:
                await self._retry_published(msg, envelope, str(result.get("detail")))
            else:
                await msg.nak(delay=5)
            return
        await msg.ack()

    async def _retry_published(self, msg: Msg, envelope: dict[str, Any], detail: str) -> None:
        """A published fact failed transiently: nak with exponential backoff
        (5 s, 10 s, ... capped at 300 s, ~25 min over max_deliver). JetStream
        drops a message after max_deliver without moving it anywhere, so the
        LAST delivery records a durable, retryable `retry-exhausted` hold and
        acks: the fact is never lost silently (`--status` goes red,
        `--hold-retry` re-projects it)."""
        try:
            delivered = int(msg.metadata.num_delivered)
        except Exception:  # noqa: BLE001 - no metadata: treat as the first delivery
            delivered = 1
        if delivered >= MAX_DELIVER:
            hold_id = self.projector.state.add_hold(
                kind="retry-exhausted", reason=detail, event_id=str(envelope.get("id")), envelope=envelope
            )
            log.error("published %s retry-exhausted after %d deliveries (hold %s): %s",
                      envelope.get("id"), delivered, hold_id[:8], detail)
            await msg.ack()
            return
        await msg.nak(delay=min(5 * 2 ** (delivered - 1), 300))

    async def run(self, *, once: bool = False) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._stop.set)
        if self.resolve_mode != "off":
            has_key = await asyncio.to_thread(resolver.jev_key)
            log.info("resolver mode=%s jev=%s", self.resolve_mode,
                     "key ok" if has_key else "NO KEY (deterministic matches only)")
        self.schedule_all_held()  # startup sweep: every slug already waiting
        # One pump per input: a slow published fetch never stalls the created input.
        await asyncio.gather(*(self._pump(name, sub, once) for name, sub in self._subs.items()))

    async def _pump(self, name: str, sub: Any, once: bool) -> None:
        idle_since: float | None = None
        while not self._stop.is_set():
            try:
                msgs = await sub.fetch(batch=8, timeout=2)
            except TimeoutError:
                if once and idle_since is not None and (time.monotonic() - idle_since) >= self.once_idle_s:
                    # --once: one full idle pass over this input's pending backlog;
                    # run() returns when every input's pump is idle.
                    return
                idle_since = idle_since if idle_since is not None else time.monotonic()
                continue
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                log.warning("%s fetch failed: %s: %s", name, type(exc).__name__, exc)
                await asyncio.sleep(2)
                continue
            idle_since = None
            for msg in msgs:
                await self._handle(msg)


def parse_inputs(value: str) -> tuple[str, ...]:
    """ARTIFACT_VAULT_INPUTS: a comma list drawn from ALL_INPUTS (default: both)."""
    names = tuple(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))
    unknown = [n for n in names if n not in ALL_INPUTS]
    if unknown or not names:
        raise ValueError(f"ARTIFACT_VAULT_INPUTS must be a non-empty list of {ALL_INPUTS}, got {value!r}")
    return names


def _default_state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "artifact-vault-projector"


def run_backfill(projector: Projector, args: argparse.Namespace) -> int:
    """--backfill: the dry-run counts; with --apply, the bounded rate-limited run.

    Exit 0 on success, 2 on a source or argument error. One JSON document on stdout;
    with --apply the dry-run counts are also logged before the run starts."""
    max_files = getattr(args, "max_files", None)
    max_bytes = getattr(args, "max_bytes", None)
    rate = getattr(args, "rate", None)
    max_files = backfill_mod.DEFAULT_MAX_FILES if max_files is None else max_files
    max_bytes = backfill_mod.DEFAULT_MAX_BYTES if max_bytes is None else max_bytes
    rate = backfill_mod.DEFAULT_RATE if rate is None else rate
    if max_files < 1 or max_bytes < 1 or not (rate > 0) or not math.isfinite(rate):
        print("--max-files, --max-bytes and --rate must be positive", file=sys.stderr)
        return 2
    try:
        facts_file = getattr(args, "facts_file", None)
        facts, unreadable = (
            fact_history.read_jsonl(facts_file) if facts_file else fact_history.read_candystore()
        )
    except fact_history.FactSourceError as exc:
        print(f"backfill source error: {exc}", file=sys.stderr)
        return 2
    job = backfill_mod.Backfill(projector, facts, max_files=max_files, max_bytes=max_bytes, rate=rate,
                                unreadable=unreadable)
    if not getattr(args, "apply", False):
        print(json.dumps({"dry_run": job.plan(), "applied": False}, indent=2))
        return 0
    report = job.run(announce=lambda counts: log.info("backfill dry run: %s", json.dumps(counts)))
    print(json.dumps({**report, "applied": True}, indent=2))
    return 0


def run_adopt_ownership(projector: Projector, args: argparse.Namespace) -> int:
    """--adopt-ownership: give the files the sink wrote before ownership rows existed their rows (and collapse
    `-<sha8>` siblings into the primary); --split also divides folders two artifacts share. Dry run unless
    --apply. One JSON document on stdout; exit 2 when the fact history cannot be read."""
    try:
        facts_file = getattr(args, "facts_file", None)
        facts, _unreadable = (
            fact_history.read_jsonl(facts_file) if facts_file else fact_history.read_candystore()
        )
    except fact_history.FactSourceError as exc:
        print(f"adopt source error: {exc}", file=sys.stderr)
        return 2
    try:
        job = adopt_mod.Adoption(projector, facts, split=getattr(args, "split", False),
                                 apply=getattr(args, "apply", False), log=log.info,
                                 strip_frontmatter=strip_editor_frontmatter, note_identity=pointer_note_identity)
        report = job.run()
    except vault_moves.MoveError as exc:
        print(f"adopt refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


def run_retire(projector: Projector, args: argparse.Namespace) -> int:
    """--retire ARTIFACT_ID...: take probe artifacts out of the vault (the sink's own untouched files, its pointer
    note, its ownership rows; projection rows stay as a tombstone). Dry run unless --apply. One JSON document on
    stdout; exit 2 for a malformed id or an id the projector never projected (a typo must not read as done)."""
    try:
        job = retire_mod.Retirement(projector, list(args.retire), apply=getattr(args, "apply", False), log=log.info,
                                    note_identity=pointer_note_identity, untouched=untouched_since_written)
    except retire_mod.RetireError as exc:
        print(f"retire refused: {exc}", file=sys.stderr)
        return 2
    report = job.run()
    print(json.dumps(report, indent=2))
    return 2 if any(e["status"] == "unknown" for e in report["artifacts"]) else 0


async def amain(args: argparse.Namespace) -> int:
    try:
        mapping = load_mapping(args.mapping or _env("ARTIFACT_VAULT_MAPPING", ""))
    except MappingError as exc:
        print(f"mapping error: {exc}", file=sys.stderr)
        return 2
    vault_root = Path(args.vault_root or _env("ARTIFACT_VAULT_ROOT", ""))
    if not vault_root or str(vault_root) == ".":
        print("vault root is required (--vault-root or ARTIFACT_VAULT_ROOT)", file=sys.stderr)
        return 2
    state = ProjectorState(Path(_env("ARTIFACT_VAULT_STATE_DB", str(_default_state_dir() / "state.sqlite3"))))
    try:
        writer = VaultWriter(vault_root, mapping)
        store_root = Path(_env("ARTIFACT_VAULT_STORE", str(_default_state_dir() / "../artifact-sidecar/store")))
        tz = _env("ARTIFACT_VAULT_TZ", "America/New_York")
        mapping_file = args.mapping or _env("ARTIFACT_VAULT_MAPPING", "")
        projector = Projector(state=state, writer=writer, store_root=store_root, tz=tz,
                              mapping_path=Path(mapping_file) if mapping_file else None,
                              history=fact_history.artifact_shas)

        if args.holds:
            print(json.dumps(state.holds(include_resolved=args.all), indent=2))
            return 0
        if args.hold_resolve_map:
            slug, vault_dir = args.hold_resolve_map
            if not (args.mapping or _env("ARTIFACT_VAULT_MAPPING", "")):
                print("mapping file path required to record a mapping", file=sys.stderr)
                return 2
            # Same locked, validated, $-key-preserving writer the resolver uses.
            projector.write_mapping(slug, vault_dir)
            # Resolving a hold also projects its preserved envelope (marking it
            # alone left the artifact out of the vault forever — the durable
            # already acked it).
            hold_kind = projector.state.held_slugs().get(slug, "none")
            budget = cli_budget(args)
            projected = list(projector.reproject_iter(slug, {"mapped_to": vault_dir}, budget))
            resolved = sum(1 for r in projected if r["kind"] in ("projected", "duplicate"))
            state.record_operator_mapping(slug, vault_dir, hold_kind=hold_kind,
                                          outcome=projector._tally(projected))
            print(json.dumps({"mapping_file": str(projector.mapping_path), "resolved_holds": resolved,
                              "projections": projected, "budget": budget.report()}))
            return 0
        if getattr(args, "move_folder", None):
            src, dst = args.move_folder
            try:
                report = projector.move_folder(src, dst, rewrite_links=not getattr(args, "no_relink", False),
                                               remap=not getattr(args, "no_remap", False))
            except (vault_moves.MoveError, MappingError) as exc:
                print(f"move refused: {exc}", file=sys.stderr)
                return 2
            print(json.dumps(report, indent=2))
            return 0
        if getattr(args, "resolutions", False):
            print(json.dumps(state.resolutions(), indent=2))
            return 0
        if getattr(args, "backfill", False):
            return run_backfill(projector, args)
        if getattr(args, "adopt_ownership", False):
            return run_adopt_ownership(projector, args)
        if getattr(args, "retire", None):
            return run_retire(projector, args)
        if getattr(args, "resolve", None) is not None:
            # Dry run unless --apply: show what the resolver would do per held slug.
            registry = resolver.fetch_registry(_env("ARTIFACT_VAULT_REGISTRY_URL", resolver.DEFAULT_REGISTRY_URL))
            held = state.held_slugs()
            slugs = args.resolve or resolver.order_slugs(list(held), registry)
            out = []
            budget = cli_budget(args)  # one budget for the whole run, not one per slug
            for slug in slugs:
                if getattr(args, "apply", False):
                    out.append(projector.resolve(slug, registry=registry, apply=True,
                                                 force=getattr(args, "force", False), budget=budget))
                    continue
                kind = projector.current_hold_kind(slug)
                if kind is None:
                    out.append({"slug": slug, "action": "reproject", "target": writer.mapping[slug]})
                else:
                    out.append(projector.decide(slug, kind, registry=registry).to_json())
            print(json.dumps(out if not getattr(args, "apply", False) else {"results": out, "budget": budget.report()},
                             indent=2, default=str))
            return 0
        if args.hold_retry:
            # Re-project every missing-target hold whose project dir is back
            # (restored, or remapped in the mapping file), and every published
            # fetch-mismatch or retry-exhausted hold (it re-fetches: the object
            # may be republished with the manifest's bytes, or MinIO is back), and every
            # unsafe-path hold (the safe-path rules loosen: a hidden file is skipped now, not fatal).
            # Still-missing ones stay held; nothing is ever created at the project level.
            # One budget for the whole run (same caps and pacing as --backfill); a hold it refuses
            # stays held for the next --hold-retry.
            retried = []
            budget = cli_budget(args)
            for hold in state.holds():
                if hold["kind"] not in ("missing-target", "fetch-mismatch", "retry-exhausted", "unsafe-path"):
                    continue
                envelope = state.hold_envelope(hold["hold_id"]) or {}
                held_slug = ((envelope.get("data") or {}).get("project") or {}).get("slug")
                if not isinstance(held_slug, str) or held_slug not in writer.mapping:
                    continue
                if writer.project_dir_missing(held_slug):
                    continue
                files, size = projector.planned_cost(envelope)
                if not budget.admit(files, size):
                    break
                budget.pace(files)
                budget.charge(files, size)
                result = projector.handle(envelope)
                projector.settle_hold(hold["hold_id"], result, {"retried_to": writer.mapping[held_slug]})
                retried.append({"hold_id": hold["hold_id"], "slug": held_slug, **result})
            print(json.dumps({"retried": retried, "budget": budget.report()}, indent=2))
            return 0
        if args.status:
            holds = state.holds()
            missing_targets = writer.missing_targets()
            print(json.dumps({
                "vault_root": str(writer.root),
                "mapping": writer.mapping,
                "missing_targets": missing_targets,
                "projections": state.counts(),
                "unresolved_holds": len(holds),
                "unresolved_hold_kinds": sorted({h["kind"] for h in holds}),
            }, indent=2))
            return 1 if (holds or missing_targets) else 0
        if args.plan:
            print(json.dumps({
                "vault_root": str(writer.root),
                "mapping": writer.mapping,
                "timezone": tz,
                "rules": [
                    "full canonical schema+invariants validated before any write",
                    "date folder = origin.created_at (source event time) in " + tz,
                    "explicit mapping only; unmapped slug -> durable hold; the resolver maps it (exact folder name first), "
                    "else it lands in " + projector.default_landing + "/<slug> (mapping key $default moves the root)",
                    "hidden (leading .) or over-200-byte files are skipped per file, never the whole fact; the note lists them",
                    "republish: files this sink wrote are replaced in place when untouched (sha recorded), dropped files "
                    "removed when untouched, a hand-edited file keeps a -<sha8> sibling; two artifacts of one name+day never share a folder",
                    "re-projecting held facts (--hold-retry, --resolve --apply, --hold-resolve-map, the live resolver) obeys the "
                    "backfill budget: --max-files/--max-bytes/--rate",
                    "mapped project dir must already exist; missing -> durable missing-target hold, never recreated",
                    "malformed envelope -> durable deadletter hold",
                    "existing files never overwritten; deterministic -<sha8> suffix; actual path recorded",
                    "source/render digests+lengths verified pre-write; render ext from its own media type",
                    "dirfd+O_NOFOLLOW traversal; O_EXCL tmp + no-clobber hard link; dir fsync",
                    "inputs: created (sidecar store bytes) and published (project.artifact.published fact), "
                    "one durable each; ARTIFACT_VAULT_INPUTS=" + ",".join(ALL_INPUTS) + " by default",
                    "published/minio-projects: every manifest file fetched by anonymous https GET, length+sha256 "
                    "checked against the fact BEFORE anything is written; layout <project dir>/<url_date>/<name>/<path>",
                    "published date folder = data.artifact.url_date, else origin.published_at in " + tz,
                    "published sha/length mismatch or gone object (403/404/410) -> durable fetch-mismatch hold; "
                    "timeout/5xx -> nak; malformed path (empty, .., slash, control char) -> durable unsafe-path deadletter",
                    "every accepted published fact gets a <date>/<name>.md pointer note (no-clobber, -<sha8>); "
                    "pointer-only facts (host not minio-projects, over 64 MiB, a null sha256) get only the note, "
                    "never fetched, one row whose vault_path is the note, and are held when unmapped like bytes",
                    "pointer note content: allowlisted fact fields only, location-stable (no fact id, digest, "
                    "sizes), entry_url only for hosts " + "/".join(PUBLIC_HOSTS) + "; a share note says the link "
                    "is not recorded; no share token, share URL or share_token_sha256 ever reaches the vault",
                    "file/folder name clash between the two inputs -> deterministic -<sha8> sibling, never overwritten",
                    "history: --backfill (dry run) / --backfill --apply projects the newest recorded published fact per "
                    "artifact_id through handle() within --max-files/--max-bytes/--rate; projected or held facts are skipped",
                ],
            }, indent=2))
            return 0

        nats_url = _env("ARTIFACT_VAULT_NATS_URL", "nats://127.0.0.1:4222")
        durable = _env("ARTIFACT_VAULT_DURABLE", "bloodbank-artifact-vault-projector")
        published_durable = _env("ARTIFACT_VAULT_PUBLISHED_DURABLE", DEFAULT_PUBLISHED_DURABLE)
        backfill = _env("ARTIFACT_VAULT_BACKFILL", "") == "1"
        try:
            inputs = parse_inputs(_env("ARTIFACT_VAULT_INPUTS", ",".join(ALL_INPUTS)))
        except ValueError as exc:
            print(f"inputs error: {exc}", file=sys.stderr)
            return 2
        for slug, reason in writer.missing_targets().items():
            log.warning("mapping %r: %s — its artifacts will be held", slug, reason)
        runtime = Runtime(projector, resolve_mode=_env("ARTIFACT_VAULT_RESOLVE", "auto"))
        log.info(
            "connecting %s inputs=%s created=%s@%s published=%s@%s",
            nats_url, ",".join(inputs), durable, PROJECTOR_SUBJECT, published_durable, PUBLISHED_SUBJECT,
        )
        await runtime.connect(
            nats_url, durable, backfill=backfill, inputs=inputs, published_durable=published_durable
        )
        log.info("subscribed; projecting")
        await runtime.run(once=args.once)
        return 0
    finally:
        state.close()


def cli_budget(args: argparse.Namespace) -> "backfill_mod.Budget":
    """The operator-run budget: the backfill's --max-files/--max-bytes/--rate, for every command
    that re-projects held facts (--hold-resolve-map, --resolve --apply, --hold-retry)."""
    return backfill_mod.Budget(
        getattr(args, "max_files", backfill_mod.DEFAULT_MAX_FILES),
        getattr(args, "max_bytes", backfill_mod.DEFAULT_MAX_BYTES),
        getattr(args, "rate", backfill_mod.DEFAULT_RATE),
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Project bloodbank.project.artifact.created and .published into the vault"
    )
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--holds", action="store_true", help="list unresolved holds/deadletters")
    parser.add_argument("--all", action="store_true", help="include resolved holds")
    parser.add_argument("--hold-resolve-map", nargs=2, metavar=("SLUG", "VAULT_DIR"))
    parser.add_argument(
        "--move-folder", nargs=2, metavar=("SRC", "DST"),
        help="merge vault folder SRC into DST (vault-relative), remap its slugs, fix links into it",
    )
    parser.add_argument("--no-relink", action="store_true", help="with --move-folder: leave note links alone")
    parser.add_argument(
        "--no-remap", action="store_true",
        help=("with --move-folder: move this batch only. The slug keeps its mapping (a directory-name slug "
              "such as `tmp` keeps landing in its own folder; the moved files are re-homed, future ones are not)"),
    )
    parser.add_argument(
        "--resolve", nargs="*", metavar="SLUG",
        help="ask the resolver (evidence + Jev) where held slugs belong; dry run unless --apply",
    )
    parser.add_argument("--apply", action="store_true", help="with --resolve or --backfill: apply (default is a dry run)")
    parser.add_argument("--force", action="store_true", help="with --resolve --apply: re-ask unchanged holds")
    parser.add_argument("--resolutions", action="store_true", help="list recent resolver decisions")
    parser.add_argument(
        "--hold-retry", action="store_true",
        help=("re-project held facts whose cause is gone: missing-target holds whose project dir exists "
              "again, fetch-mismatch and retry-exhausted holds (re-fetch), and unsafe-path holds "
              "(re-validated under the current path rules); within --max-files/--max-bytes/--rate"),
    )
    parser.add_argument(
        "--backfill", action="store_true",
        help="project recorded published facts that never reached the vault (dry-run counts unless --apply)",
    )
    parser.add_argument("--facts-file", metavar="PATH",
                        help="with --backfill or --adopt-ownership: read facts from a JSONL file, not Candystore")
    parser.add_argument(
        "--adopt-ownership", action="store_true",
        help=("record ownership of the files the sink wrote before ownership rows existed (a file equal to one of "
              "its artifact's own fact revisions), collapse their -<sha8> siblings; dry run unless --apply"),
    )
    parser.add_argument(
        "--retire", nargs="+", metavar="ARTIFACT_ID",
        help=("DW-38: remove a probe artifact from the vault: the files the sink wrote and nobody edited, its "
              "pointer note while it is still the sink's own, its ownership rows (projection rows stay as a "
              "tombstone so a replay does not bring it back); dry run unless --apply"),
    )
    parser.add_argument("--split", action="store_true",
                        help="with --adopt-ownership: divide folders two artifacts share, one folder per artifact")
    parser.add_argument("--max-files", type=int, default=backfill_mod.DEFAULT_MAX_FILES,
                        help="per-run budget of planned vault files for --backfill --apply, --hold-retry, --hold-resolve-map and --resolve --apply (default %(default)s)")
    parser.add_argument("--max-bytes", type=int, default=backfill_mod.DEFAULT_MAX_BYTES,
                        help="per-run budget of planned vault bytes, same commands (default 256 MiB)")
    parser.add_argument("--rate", type=float, default=backfill_mod.DEFAULT_RATE,
                        help="planned vault files per second, same commands (default %(default)s)")
    parser.add_argument("--once", action="store_true", help="drain the pending backlog, then exit")
    parser.add_argument("--mapping", help="path to explicit slug->dir mapping JSON")
    parser.add_argument("--vault-root", help="vault root directory")
    args = parser.parse_args()
    try:
        return asyncio.run(amain(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
