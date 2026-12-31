#!/usr/bin/env python3
"""Artifact parity reconciler: makes a missed artifact event detectable automatically.

READ-ONLY against every source (MinIO via `mc ls`, R2 via `video.py --list`, sqlite
opened with mode=ro, Candystore via SELECT only). It writes only its own report,
dedupe state and Prometheus textfile.

Legs (each answers "is everything that exists also on the bus / downstream?"):

  published  cutover audit (story 5.6): since the 5.5 lock (--cutover-file, default
             ops/live/artifact-lock-cutover.json) the service is the only writer, so every storage
             location whose newest object is newer than the cutover must be known to the service
             sqlite (--service-db, mode=ro: `location` + `ledger`). Listings: MinIO `projects`
             (<project>/<date>/<name>/), `share` (<token>/<name>/), `artifact-private`
             (<slug>/<name>/, listed with the vault projector's read-only item through an
             ephemeral MC_HOST_ env, never a file or argv) and R2 videos. Classes: `direct_write`
             (no location row, or no ledger row for its artifact), `write_after_ledger` (objects
             newer than the artifact's last ledger update by more than --republish-slack-minutes;
             id suffix #after-ledger), `present_after_delete` (tombstoned but objects remain;
             #after-delete). Hubs, hidden names and the ship-board prefix are ignored; pre-cutover
             locations are only counted in the detail. Any other post-cutover key outside the layout
             (legacy <project>/<uuid>/, flat keys, shallow share/private keys) is a `direct_write_nonstandard`.
             Candystore is not consulted here: facts are the `command` leg's job.
  sidecar    artifact-sidecar captures against the artifact.create commands it sent (story 5.2):
             unresolved holds; commands awaiting a terminal reply (`sidecar-command:<id>`, pending
             or exhausted); commands the service rejected (`sidecar-rejected:<id>`); captures with
             no command (`sidecar-capture:<artifact_id>@<rev>`); commands answered
             published/duplicate/superseded whose command_id is missing from the service ledger
             (`sidecar-ledger:<id>`, --service-db, mode=ro). A deduped command is not a miss. A
             sidecar db from before the migration (no `command_id` column) is all legacy.
  vault      artifact-vault-projector: project.artifact.published facts in Candystore (older
             than grace) with no projection, split into unresolved hold / resolved hold / no
             trace at all. Only the newest fact of an artifact_id can project, so a fact is
             covered when its id is projected or a NEWER fact of the same artifact_id is
             (`superseded`, counted in the detail); ids listed under `vault_facts` in
             parity-acknowledged.json (facts that can never project) are reported as
             `acknowledged`, never a miss. The sink's sqlite is opened read only.
  vault_created  the same sink's CREATED input (no longer emitted by the sidecar since 5.2; history only): artifact.created facts
             (older than grace) with no projection, split like `vault`; ids under
             `vault_created_facts` in parity-acknowledged.json are `acknowledged`.
  hook       write-family agent.tool.requested with no agent.tool.completed in the last --hook-hours (24),
             per actor.cli, paired by tool_call_id AND invocation_id (a session), so an id reused in another
             session cannot mask a loss. Hermes calls made inside an execute_code script are measured like
             any call: since hermes a4a21828208 (DW-56) they carry `<outer id>#nested-<n>` on both hooks
             (detail.nested_measured). Only rows older than HOOK_NESTED_CUTOFF in the old shape (a
             synthesized 32 hex id, payload.extra.tool_call_id empty, post_tool_call suppressed) are out of
             the leg (detail.nested_unpairable); an old-shape row after it is a miss. DW-50, two rules:
             (A) a PROVABLY ABANDONED unpaired call is not a miss (detail.abandoned_count, a capped
             detail.abandoned sample with a reason). The proof is the CLI's own record of how the call ended,
             never the file system (a landed write whose file was later deleted or renamed looks exactly like
             one that never landed, and the request time trails the real write by 10 s and more): the claude
             transcript (~/.claude/projects/*/<invocation_id>.jsonl and its subagents/) or the hermes profile
             state.db (`messages`, role tool). A result recorded as an error (user rejected, interrupted, a
             PreToolUse hook deny, a failed patch) wrote nothing, so the call is abandoned. A result that ran,
             no result at all (the agent died mid-call), no record on this host (another host, a deleted
             transcript), a CLI without a reader (codex: no apply_patch call has ever reached the bus, so
             there is no recorded shape to read) or a remote host field stays a miss, with a `reason`. At
             most HOOK_RECORD_GROUP_CAP sessions/profiles are read per run; the rest stay misses.
             (B) the remaining misses stay listed and counted in `missing`, but the leg is TOLERATED
             (leg.tolerated) while EVERY CLI is within --hook-unpaired-budget (a rate, default 0.002) of its own
             write requests: allowed_by_cli = floor(rate * requested_by_cli), and a CLI none of whose calls
             paired is never tolerated, so a small CLI with total hook loss cannot hide under the big ones'
             allowance. A tolerated leg is clean for `ok`, the zero streak, the alert and the reset alert and
             the exit code (all through leg_clean); systemic hook loss (a CLI's PostToolUse broken) is far over
             its budget, so it still breaks the streak and alerts. --hook-unpaired-budget 0 is strict.
  command    the artifact.create command door (artifact-service, I-16): ledger rows that are
             not terminal (`failed`, final 0; the service gives a retryable failed row nobody
             resent for 14 days the final state `abandoned`, DW-22), `published` rows (within --window-days) whose
             fact is not in Candystore (fact id = outbox event_id, else idempotency_key),
             outbox rows never published, client spool `.rejected/` records and stale
             pending spool entries. Reads the service sqlite (--service-db, mode=ro) and the
             client spool (--command-spool) read only; ids, states, ages and error codes only.

A "miss" only counts once it is older than --grace-minutes (default 15); younger
ones are reported as pending. Exit 1 when any leg is not clean (leg_clean: a miss older than
grace, over budget for the hook leg; a tolerated hook leg exits 0), 2 when a leg could not be
evaluated, 0 otherwise; --soft-exit turns exit 1 into 0
so a Candybar run does not fail on a legitimate backlog (the alert is the signal).

Outputs: human summary, --json (full report; the missing keys are capped at
--max-list per leg with an explicit `truncated` count, 0 = no cap), a full uncapped
last-report.json, and a Prometheus textfile for node-exporter's textfile collector:
  artifact_parity_missing{leg}  artifact_parity_expected{leg}  (missing stays the raw count)
  artifact_parity_leg_tolerated{leg}  (1 when the leg has misses within its budget, counted clean)
  artifact_hold_oldest_age_seconds{stage}  (plus _count, _pending, leg_up, last_run)
  artifact_parity_zero_streak_days  artifact_parity_leg_zero_streak_days{leg}
  artifact_parity_zero_streak_resets_total  (the zero streak, see below)
  artifact_parity_last_full_run_timestamp_seconds  (only once a full run has written the streak)

Zero streak (<state-dir>/streak.json): updated only by a run that covers every leg and writes state.
A leg's streak starts at its first clean run (clean = leg_clean: no miss, or only a tolerated one), resets on a miss, and is cleared when the leg stays
unreadable longer than --streak-max-gap-hours (a blind leg is not a clean leg). A gap longer than that
between two full runs clears every leg (reset reason "gap"), and a streak file that exists but cannot be
read restarts the streak as a reset ("state-unreadable"). The overall streak is the latest leg start when
every leg has one. ops/live/live-gate.py reads it to flip the Atlas
record to `live` after 7 clean days. --alert also sends ONE ntfy per reset of a running streak.

--alert sends ONE ntfy summary (via ntfy-alert) when a leg that is not clean has NEW misses since
the last alert (per-id dedupe in `alerted`), or has just turned not clean and that episode has not
been alerted yet (`episode_alerted`, reset whenever the leg is clean or tolerated), so a hook leg
pushed over its budget only by a smaller denominator still alerts. A first run is a single summary,
never one line per miss. A tolerated leg never alerts. Re-alerts are rate limited to
--alert-min-interval-hours unless a triggering leg had zero misses at the last run, or was tolerated
and its new misses alone exceed its whole budget (a systemic jump, not a hover over the budget line);
an episode held back by the limit stays pending and alerts once the limit has passed. State keys:
alerted, episode_alerted, last_counts (raw), last_tolerated, last_alert_at.

Usage:
  python3 artifact-parity.py                 # human summary, writes metrics + state
  python3 artifact-parity.py --json
  python3 artifact-parity.py --alert --soft-exit      # what the Candybar runs
  python3 artifact-parity.py --legs published,hook --no-metrics --no-state
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path

HOME = Path.home()
SIDECAR_DB = HOME / ".local/state/artifact-sidecar/state.sqlite3"
VAULT_DB = HOME / ".local/state/artifact-vault-projector/state.sqlite3"
STATE_DIR = HOME / ".local/state/artifact-parity"
METRICS_FILE = HOME / ".local/state/node-exporter-textfile/artifact-parity.prom"
VIDEO_PY = HOME / ".agents/skills/artifacts/scripts/video.py"
SERVICE_DB = HOME / ".local/state/artifact-service/state.sqlite3"
NTFY_ALERT = HOME / ".local/bin/ntfy-alert"
CUTOVER_FILE = Path(__file__).resolve().parent / "artifact-lock-cutover.json"
# The vault projector's read-only item for artifact-private ("MinIO private reader"), by UUID; same item the
# projector's env.op reads. Used only to list the bucket for the published audit.
PRIVATE_OP_ITEM = "2azj69rbv4w5e46jk5vaz8e4s2"
PRIVATE_ALIAS = "parityprivate"
# Buckets that always hold pre-lock history; an empty listing of one is a broken source (see Sources.mc_list).
CANARY_BUCKETS = ("projects", "share")
PRIVATE_ENDPOINT = "https://s3.delo.sh"
# Non-final ledger rows nobody can resolve (a retryable `failed` whose blob is gone for good), by command_id,
# each with the reason. Tracked in git so an acknowledgment is reviewed, never an invisible local file.
ACKNOWLEDGED = Path(__file__).resolve().parent / "parity-acknowledged.json"

ALL_LEGS = ("published", "sidecar", "vault", "vault_created", "hook", "command")
PUBLISHED_TYPE = "bloodbank.project.artifact.published"
CREATED_TYPE = "bloodbank.project.artifact.created"
OUTBOX_MAX_ATTEMPTS = 20  # services/artifact-sidecar/sidecar.py OUTBOX_MAX_ATTEMPTS
WRITE_FAMILY = ("write", "edit", "multiedit", "notebookedit", "write_file", "patch", "apply_patch")
# The CLIs whose own session record the hook leg can read to prove an unpaired call wrote nothing (DW-50).
CLAUDE_PROJECTS = HOME / ".claude/projects"  # override: ARTIFACT_PARITY_CLAUDE_PROJECTS (os.pathsep list)
HERMES_PROFILES = HOME / ".hermes/profiles"  # override: ARTIFACT_PARITY_HERMES_PROFILES
RECORD_CLIS = ("claude", "hermes")
HOOK_RECORD_GROUP_CAP = 50  # sessions/profiles read per run; a systemic loss is over budget long before this
SESSION_KEY_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_.-]{7,127}$")  # a claude session id, never a path
PROFILE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")  # a hermes profile name, never a path
ABANDONED_SAMPLE_CAP = 25
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TOKEN_RE = re.compile(r"^[0-9a-f]{16,}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
NIL_UUID = "00000000-0000-0000-0000-000000000000"
FACT_CHUNK = 200
PSQL_TIMEOUT_S = 180
PSQL_STATEMENT_TIMEOUT_MS = 170_000  # server side, just under the client timeout
STAGES = (
    "sidecar_hold_tool_write", "sidecar_hold_reply", "sidecar_hold_other",
    "sidecar_outbox_pending", "sidecar_outbox_exhausted", "sidecar_command_rejected",
    "sidecar_capture_without_command", "sidecar_command_not_in_ledger",
    "vault_hold_unmapped", "vault_untraced",
)


def default_command_spool() -> Path:
    """Same resolution as bus.py command_spool_dir()."""
    base = os.environ.get("ARTIFACTS_COMMAND_SPOOL")
    if base:
        return Path(base).expanduser()
    return Path(os.environ.get("XDG_STATE_HOME") or str(HOME / ".local/state")) / "artifacts" / "command-spool"


class SourceError(RuntimeError):
    """A source could not be read; the leg reports `error`, other legs still run."""


# ----------------------------------------------------------------------------- time

def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_ts(value) -> dt.datetime | None:
    """RFC3339 / mc / postgres timestamps (any fractional width, Z or offset) -> aware UTC."""
    if not value:
        return None
    text = str(value).strip().replace(" ", "T", 1) if " " in str(value) and "T" not in str(value) else str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    text = re.sub(r"([+-]\d{2})$", r"\1:00", text)  # postgres "+00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def age_s(then: dt.datetime | None, now: dt.datetime) -> int | None:
    return None if then is None else max(0, int((now - then).total_seconds()))


def fmt_age(seconds: int | None) -> str:
    if seconds is None:
        return "n/a"
    if seconds >= 86400:
        return f"{seconds // 86400}d{(seconds % 86400) // 3600}h"
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60}m"
    return f"{seconds // 60}m"


# ----------------------------------------------------------------------------- sources

class Sources:
    """Every read the reconciler does. Tests replace this class; nothing else shells out."""

    def private_env(self) -> tuple[dict, list[str]]:
        """Child env with an ephemeral MC_HOST_<alias> for the private host's read-only item (the vault
        projector's), plus the secret strings to scrub from any message. Never written to a file or argv."""
        item = os.environ.get("ARTIFACT_PARITY_PRIVATE_OP_ITEM", PRIVATE_OP_ITEM)
        op = os.environ.get("ARTIFACT_PARITY_OP") or shutil.which("op") or str(HOME / ".local/bin/op")
        values = []
        for field in ("username", "credential"):
            try:
                proc = subprocess.run([op, "read", f"op://DeLoSecrets/{item}/{field}"],
                                      capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                proc = None
            value = proc.stdout.strip() if proc is not None and proc.returncode == 0 else ""
            if not value:
                raise SourceError(f"artifact-private listing credentials unavailable (vault item {item})")
            values.append(value)
        user, secret = values
        quote = lambda v: urllib.parse.quote(v, safe="")  # noqa: E731
        env = dict(os.environ)
        scheme, host = PRIVATE_ENDPOINT.split("://", 1)
        env[f"MC_HOST_{PRIVATE_ALIAS}"] = f"{scheme}://{quote(user)}:{quote(secret)}@{host}"
        return env, [user, secret, quote(user), quote(secret)]

    def mc_list(self, bucket: str) -> list[dict]:
        mc = os.environ.get("ARTIFACT_PARITY_MC") or shutil.which("mc") or "/usr/local/bin/mc"
        env, scrub = None, []
        if bucket == "artifact-private":  # not readable by the agent alias; list it with the read-only item
            alias = PRIVATE_ALIAS
            env, scrub = self.private_env()
        else:
            alias = os.environ.get("ARTIFACTS_MC_ALIAS", "artifacts")
        try:
            proc = subprocess.run([mc, "ls", "--json", "--recursive", f"{alias}/{bucket}/"],
                                  capture_output=True, text=True, timeout=180, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceError(f"mc ls {bucket}: {exc}") from exc
        if proc.returncode != 0:
            err = proc.stderr.strip()
            for secret in scrub:  # scrub the whole text first: a secret straddling the cut must not leak its head
                err = err.replace(secret, "***")
            err = err[:200]
            raise SourceError(f"mc ls {bucket} exited {proc.returncode}: {err}")
        rows = []
        for line in proc.stdout.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") == "file" and row.get("key"):
                rows.append({"key": row["key"], "mtime": row.get("lastModified"),
                             "size": row.get("size", 0)})
        # Vacuous-clean canary: `mc ls --json --recursive` on an alias that is not configured treats the
        # path as a local directory and exits 0 with no output. projects and share always hold the
        # pre-lock history, so an empty listing is a broken source, never a clean audit.
        if not rows and bucket in CANARY_BUCKETS:
            raise SourceError(f"mc ls {bucket} listed no objects (alias {alias!r} missing or bucket unreadable?)")
        return rows

    def r2_videos(self) -> list[dict]:
        py = os.environ.get("ARTIFACT_PARITY_VIDEO_PYTHON") or "/usr/bin/python3"
        if not Path(py).exists():
            py = sys.executable
        script = os.environ.get("ARTIFACT_PARITY_VIDEO_PY") or str(VIDEO_PY)
        try:
            proc = subprocess.run([py, script, "--list"], capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceError(f"video.py --list: {exc}") from exc
        try:
            payload = json.loads(proc.stdout)
        except ValueError as exc:
            raise SourceError(f"video.py --list gave no JSON (exit {proc.returncode}): "
                              f"{(proc.stdout or proc.stderr).strip()[:200]}") from exc
        if not payload.get("ok"):
            raise SourceError(f"video.py --list: {payload.get('error', 'not ok')}")
        videos = list(payload.get("videos", []))
        if not videos:  # same canary as mc_list: the video bucket holds pre-lock history
            raise SourceError("video.py --list listed no videos (reader token or bucket unreadable?)")
        return videos

    def psql_rows(self, sql: str) -> list[dict]:
        """SELECT through Candystore; the SQL must produce one JSON object per row."""
        prefix = shlex.split(os.environ.get(
            "ARTIFACT_PARITY_PSQL",
            "docker exec -i candystore-postgres psql -U candystore -d candystore"))
        if prefix and prefix[0] == "docker" and not shutil.which("docker"):
            prefix[0] = "/usr/bin/docker"  # a stripped executor PATH
        # The client timeout only kills `docker exec`; the backend would keep running (a 4 minute orphan per
        # failed run). A server side statement_timeout just under it ends the query with the client.
        pgopts = f"-c statement_timeout={PSQL_STATEMENT_TIMEOUT_MS}"
        env = None
        if prefix[:2] == ["docker", "exec"] or prefix[:2] == ["/usr/bin/docker", "exec"]:
            prefix = [*prefix[:2], "-e", f"PGOPTIONS={pgopts}", *prefix[2:]]
        else:
            env = {**os.environ, "PGOPTIONS": pgopts}
        try:
            proc = subprocess.run([*prefix, "-At", "-v", "ON_ERROR_STOP=1", "-c", sql],
                                  capture_output=True, text=True, timeout=PSQL_TIMEOUT_S, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceError(f"candystore query: {exc}") from exc
        if proc.returncode != 0:
            raise SourceError(f"candystore query exited {proc.returncode}: {proc.stderr.strip()[:200]}")
        rows = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line.startswith("{"):
                rows.append(json.loads(line))
        return rows

    def tool_records(self, cli: str, key: str, call_ids: set[str]) -> dict | None:
        """The CLI's own record of how each call ended, read only: {call_id: {"is_error", "text"}} for the ids
        it holds, or None when this host has no record store for `key` (a claude session id, a hermes profile)."""
        if cli == "claude":
            return self.claude_records(key, call_ids)
        if cli == "hermes":
            return self.hermes_records(key, call_ids)
        return None

    def claude_records(self, session: str, call_ids: set[str]) -> dict | None:
        """tool_result entries for call_ids in the session's transcript and its subagent transcripts."""
        if not SESSION_KEY_RE.match(session or ""):
            return None
        roots = os.environ.get("ARTIFACT_PARITY_CLAUDE_PROJECTS") or str(CLAUDE_PROJECTS)
        files: list[Path] = []
        for root in (Path(p).expanduser() for p in roots.split(os.pathsep) if p):
            files += sorted(root.glob(f"*/{session}.jsonl")) + sorted(root.glob(f"*/{session}/subagents/**/*.jsonl"))
        if not files:
            return None
        wanted = [c.encode() for c in call_ids]
        out: dict[str, dict] = {}
        for path in files:
            try:
                handle = path.open("rb")
            except OSError:
                continue
            with handle:
                for line in handle:
                    if b'"tool_result"' not in line or not any(w in line for w in wanted):
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if obj.get("type") != "user":  # api-request-blob copies and attachments are not the record
                        continue
                    content = (obj.get("message") or {}).get("content")
                    for item in content if isinstance(content, list) else []:
                        if isinstance(item, dict) and item.get("type") == "tool_result" and item.get("tool_use_id") in call_ids:
                            summary = obj.get("toolUseResult")
                            text = summary if isinstance(summary, str) else result_text(item.get("content"))
                            merge_record(out, item["tool_use_id"], bool(item.get("is_error")), text)
        return out

    def hermes_records(self, profile: str, call_ids: set[str]) -> dict | None:
        """role=tool messages for call_ids in the profile's state.db (subagent calls land in the same db)."""
        if not PROFILE_KEY_RE.match(profile or ""):
            return None
        root = Path(os.environ.get("ARTIFACT_PARITY_HERMES_PROFILES") or str(HERMES_PROFILES)).expanduser()
        db = root / profile / "state.db"
        if not db.is_file():
            return None
        ids, out = sorted(call_ids), {}
        try:
            conn = self.sqlite_ro(db)
            try:
                for i in range(0, len(ids), 500):
                    chunk = ids[i:i + 500]
                    for call_id, content in conn.execute(
                            "select tool_call_id, content from messages where role = 'tool' and tool_call_id in "
                            f"({','.join('?' * len(chunk))})", chunk):
                        merge_record(out, call_id, hermes_result_is_error(content), result_text(content))
            finally:
                conn.close()
        except (sqlite3.Error, SourceError):
            return None
        return out

    def sqlite_ro(self, path: Path) -> sqlite3.Connection:
        if not path.exists():
            raise SourceError(f"{path} does not exist")
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def command_spool(self, path: Path) -> dict:
        """The client command spool, read only: {"pending": [...], "rejected": [...], "unreadable": n}.

        Layout is bus.py's: `<id>.json` entries ({command{id}, spooled_at, sends, last_state, ...}) and
        `.rejected/<id>.json` slim records ({command_id, rejected_at, answered, error{code}, ...}). A missing
        directory is an empty spool (the client never ran), an unparseable file is only counted."""
        out = {"pending": [], "rejected": [], "unreadable": 0}

        def load(file: Path):
            try:
                return json.loads(file.read_bytes())
            except FileNotFoundError:
                return None  # vanished meanwhile
            except (OSError, ValueError, RecursionError):
                out["unreadable"] += 1
                return None

        def listing(directory: Path) -> list[Path] | None:
            """*.json files, [] for a missing directory, None (and one unreadable) when it cannot be listed."""
            try:
                return sorted(f for f in directory.iterdir() if f.suffix == ".json")
            except (FileNotFoundError, NotADirectoryError):
                return []
            except OSError:
                out["unreadable"] += 1
                return None

        files = listing(path)
        for file in files or []:
            if file.name.startswith("."):
                continue
            entry = load(file)
            if entry is None:
                continue
            try:
                command_id, spooled_at, sends = entry["command"]["id"], entry["spooled_at"], entry.get("sends", 0)
            except (KeyError, TypeError, AttributeError):
                out["unreadable"] += 1
                continue
            sends = sends if isinstance(sends, int) and not isinstance(sends, bool) else None
            out["pending"].append({"command_id": str(command_id)[:64], "spooled_at": spooled_at, "sends": sends,
                                   "last_state": None if entry.get("last_state") is None
                                              else str(entry["last_state"])[:60]})
        for file in (listing(path / ".rejected") if files is not None else []):
            rec = load(file)
            if rec is None:
                continue
            try:
                err = rec.get("error") if isinstance(rec.get("error"), dict) else {}
                out["rejected"].append({"command_id": str(rec["command_id"])[:64], "rejected_at": rec["rejected_at"],
                                        "code": str(err.get("code") or "unknown")[:60],
                                        "answered": rec.get("answered") is True})
            except (KeyError, TypeError, AttributeError):
                out["unreadable"] += 1
        return out


# ----------------------------------------------------------------------------- leg plumbing

def new_leg(name: str) -> dict:
    return {"leg": name, "status": "ok", "expected": 0, "missing": 0, "pending_in_grace": 0,
            "oldest_missing_age_seconds": None, "misses": [], "stages": {}, "detail": {}}


def finish_leg(leg: dict, misses: list[dict], cap: int) -> dict:
    """misses: [{id, age_s, ...}] already older than grace. Oldest first, capped with a count."""
    misses.sort(key=lambda m: (-(m.get("age_s") or 0), m["id"]))
    leg["missing"] = len(misses)
    leg["oldest_missing_age_seconds"] = misses[0].get("age_s") if misses else None
    leg["all_miss_ids"] = [m["id"] for m in misses]
    shown = misses if cap <= 0 else misses[:cap]
    leg["misses"] = shown
    leg["truncated"] = len(misses) - len(shown)
    return leg


def errored(name: str, exc: Exception) -> dict:
    leg = new_leg(name)
    leg.update(status="error", error=str(exc), truncated=0, all_miss_ids=[])
    return leg


def sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def result_text(content, limit: int = 120) -> str:
    """A short one-line summary of a tool result (a string, a list of text parts, or anything else)."""
    if isinstance(content, list):
        content = " ".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return " ".join(str(content or "").split())[:limit]


def merge_record(out: dict, call_id: str, is_error: bool | None, text: str) -> None:
    """A call recorded more than once (a resumed or forked transcript, a compacted copy): any result that ran
    wins, so a call is only ever counted abandoned when every informative record of it says it wrote nothing.
    is_error None is a placeholder that says nothing about the outcome and is skipped."""
    if is_error is None:
        return
    prev = out.get(call_id)
    if prev is None or (prev["is_error"] and not is_error):
        out[call_id] = {"is_error": is_error, "text": text}


def hermes_result_is_error(content) -> bool | None:
    """How a hermes tool message says the call ended. True (wrote nothing): `{"success": false, ...}`, `{"error":
    ...}` without success (hermes may append a guidance note after the JSON), or an "Error executing tool"
    string. None (no information): a compaction placeholder, a pruned "[patch] replace in ... full result: ..."
    summary or a duplicate marker; the original message, when it is still there, decides. False (ran): the rest."""
    text = str(content or "").strip()
    if text.startswith("[") and ("full result:" in text or "demoted at compaction" in text
                                 or text.startswith("[Duplicate tool output")):
        return None
    obj = None
    if text.startswith("{"):
        try:
            obj, _ = json.JSONDecoder().raw_decode(text)
        except ValueError:
            obj = None
    if isinstance(obj, dict):
        if obj.get("success") is True:
            return False
        return obj.get("success") is False or "error" in obj
    return text.startswith("Error")


# ----------------------------------------------------------------------------- leg: published

def minio_artifacts(rows: list[dict], bad: Counter | None = None) -> dict:
    """projects bucket rows -> {(project, date, name): {newest, oldest, files, bytes}}.
    `bad` counts the rows skipped for a missing or unparseable mtime."""
    out: dict = {}
    for row in rows:
        parts = row["key"].split("/")
        if len(parts) < 4 or not DATE_RE.match(parts[1]) or parts[0].startswith("index-"):
            continue  # hubs (<project>/index-*.html), legacy uuid layout, stray objects
        if parts[2].startswith("."):
            continue
        mtime = parse_ts(row.get("mtime"))
        if mtime is None:
            if bad is not None:
                bad["minio-projects"] += 1
            continue
        key = (parts[0], parts[1], parts[2])
        ent = out.setdefault(key, {"newest": mtime, "oldest": mtime, "files": 0, "bytes": 0})
        ent["newest"], ent["oldest"] = max(ent["newest"], mtime), min(ent["oldest"], mtime)
        ent["files"] += 1
        ent["bytes"] += int(row.get("size") or 0)
    return out


HUB_RE = re.compile(r"^index-[0-9a-f]{12,64}\.html$")
# The one approved writer outside the service: MinIO user `ship-board` may PutObject on
# projects/33god/<uuid>/g33-ship-board/* only (ops/live/artifact-writer-inventory.json, entry ship-board).
SHIP_BOARD = ("33god", "g33-ship-board")


def is_hub(parts: list[str]) -> bool:
    """The service's own hubs: `<project>/index-<token>.html` and `<project>/<date>/index-<token>.html`."""
    return bool(HUB_RE.match(parts[-1])) and (len(parts) == 2 or (len(parts) == 3 and bool(DATE_RE.match(parts[1]))))


def is_ship_board(parts: list[str]) -> bool:
    return len(parts) >= 4 and parts[0] == SHIP_BOARD[0] and bool(UUID_RE.match(parts[1])) and parts[2] == SHIP_BOARD[1]


def nonstandard_objects(rows: list[dict], cutoff: dt.datetime, bad: Counter | None = None) -> dict:
    """Objects in the projects bucket that sit outside <project>/<date>/<name>/ (hubs and the ship-board
    prefix excepted) and are newer than the cutover: {group: {"count", "newest"}}, grouped by the first two key
    parts. Since the 5.5 lock nothing but the service writes there, so each one is a direct write the
    published leg turns into a miss."""
    out: dict = {}
    for row in rows:
        parts = row["key"].split("/")
        if is_hub(parts) or is_ship_board(parts) or (len(parts) >= 4 and DATE_RE.match(parts[1])):
            continue
        mtime = parse_ts(row.get("mtime"))
        if mtime is None:
            if bad is not None:
                bad["minio-projects"] += 1
        elif mtime > cutoff:
            ent = out.setdefault("/".join(parts[:2]), {"count": 0, "newest": mtime})
            ent["count"] += 1
            ent["newest"] = max(ent["newest"], mtime)
    return out


def nonstandard_recent(rows: list[dict], cutoff: dt.datetime, bad: Counter | None = None) -> dict:
    """{group: object count} view of nonstandard_objects (the leg detail)."""
    return {k: v["count"] for k, v in nonstandard_objects(rows, cutoff, bad).items()}


def _count_stray(row: dict, cutoff: dt.datetime | None, bad: Counter | None, stray: Counter | None, host: str,
                 bucket: str, stray_rows: list | None = None) -> None:
    """A key outside the bucket's layout: counted in `stray` (and listed in `stray_rows`, by key hash, never the
    key: a share key's first part is its token) when newer than the cutover, in `bad` when its mtime cannot be
    read (then nobody can say whether it is newer)."""
    mtime = parse_ts(row.get("mtime"))
    if mtime is None:
        if bad is not None:
            bad[host] += 1
    elif stray is not None and cutoff is not None and mtime > cutoff:
        stray[bucket] += 1
        if stray_rows is not None:
            stray_rows.append({"host": host, "bucket": bucket, "newest": mtime,
                               "digest": hashlib.sha256(row["key"].encode()).hexdigest()[:12]})


def share_artifacts(rows: list[dict], bad: Counter | None = None, cutoff: dt.datetime | None = None,
                    stray: Counter | None = None, stray_rows: list | None = None) -> dict:
    """share bucket rows -> {(name, sha256(token)): {...}}; the token itself is never reported.
    Keys at another depth (or without a token) are counted in `stray` when newer than `cutoff`."""
    out: dict = {}
    for row in rows:
        parts = row["key"].split("/")
        if len(parts) < 3 or not TOKEN_RE.match(parts[0]):
            _count_stray(row, cutoff, bad, stray, "minio-share", "share", stray_rows)
            continue
        mtime = parse_ts(row.get("mtime"))
        if mtime is None:
            if bad is not None:
                bad["minio-share"] += 1
            continue
        key = (parts[1], hashlib.sha256(parts[0].encode()).hexdigest())
        ent = out.setdefault(key, {"newest": mtime, "files": 0})
        ent["newest"] = max(ent["newest"], mtime)
        ent["files"] += 1
    return out


def private_artifacts(rows: list[dict], bad: Counter | None = None, cutoff: dt.datetime | None = None,
                      stray: Counter | None = None, stray_rows: list | None = None) -> dict:
    """artifact-private rows -> {(slug, name): {newest, files}} (layout `<slug>/<name>/...`, hidden names skipped).
    Keys at a shallower depth are counted in `stray` when newer than `cutoff`."""
    out: dict = {}
    for row in rows:
        parts = row["key"].split("/")
        if parts[0].startswith(".") or (len(parts) > 1 and parts[1].startswith(".")):
            continue
        if len(parts) < 3:
            _count_stray(row, cutoff, bad, stray, "minio-private", "private", stray_rows)
            continue
        mtime = parse_ts(row.get("mtime"))
        if mtime is None:
            if bad is not None:
                bad["minio-private"] += 1
            continue
        ent = out.setdefault((parts[0], parts[1]), {"newest": mtime, "files": 0})
        ent["newest"] = max(ent["newest"], mtime)
        ent["files"] += 1
    return out


def load_cutover(path: Path) -> dt.datetime:
    """`cutover_utc` of the lock record (ops/live/artifact-lock-cutover.json). Unreadable is an error, never a pass."""
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise SourceError(f"cutover file {path} unreadable: {exc}") from exc
    when = parse_ts(doc.get("cutover_utc")) if isinstance(doc, dict) else None
    if when is None:
        raise SourceError(f"cutover file {path}: no parseable cutover_utc")
    return when


NON_WRITE_STATES = ("duplicate", "superseded", "rejected", "absent")  # ledger states that write no object


def read_service_locations(src: Sources, path: Path) -> tuple[dict, dict]:
    """({location: (artifact_id, deleted)}, {artifact_id: newest ledger updated_at or None}) from the service
    sqlite (mode=ro). An artifact whose ledger times are all unparseable maps to None. Only rows that can have
    written objects count (DW-48): a duplicate, superseded, rejected or absent answer touches updated_at but
    writes nothing, so it cannot mask a later direct rewrite. `failed` stays (it may have written part)."""
    with contextlib.closing(src.sqlite_ro(path)) as conn:
        locations = {r[0]: (r[1], bool(r[2])) for r in conn.execute("select location, artifact_id, deleted from location")}
        ledger: dict = {}
        marks = ",".join("?" for _ in NON_WRITE_STATES)
        for artifact_id, updated_at in conn.execute(
                f"select artifact_id, updated_at from ledger where artifact_id is not null and state not in ({marks})",
                NON_WRITE_STATES):
            when = parse_ts(updated_at)  # max in Python: SQL max() on text is only right for one timestamp format
            prev = ledger.get(artifact_id)
            ledger[artifact_id] = when if prev is None else (prev if when is None else max(prev, when))
    return locations, ledger


def leg_published(src: Sources, now: dt.datetime, a) -> dict:
    """Cutover audit (story 5.6): since the 5.5 lock the service is the only writer, so a storage location
    whose newest object is newer than the cutover must have a service `location` row backed by a ledger row
    (written in the same transaction as the objects it describes). Candystore facts are the `command` leg's job."""
    leg = new_leg("published")
    grace = now - dt.timedelta(minutes=a.grace_minutes)
    slack = dt.timedelta(minutes=a.republish_slack_minutes)
    try:
        cutover = load_cutover(a.cutover_file)
        project_rows = src.mc_list("projects")
        bad_mtime: Counter = Counter()
        projects = minio_artifacts(project_rows, bad_mtime)
        nonstandard_found = nonstandard_objects(project_rows, cutover, bad_mtime)
        nonstandard = {k: v["count"] for k, v in nonstandard_found.items()}
        stray: Counter = Counter()
        stray_rows: list = []
        share = share_artifacts(src.mc_list("share"), bad_mtime, cutover, stray, stray_rows)
        private = private_artifacts(src.mc_list("artifact-private"), bad_mtime, cutover, stray, stray_rows)
        videos = src.r2_videos()
        locations, last_ledger = read_service_locations(src, a.service_db)
    except (SourceError, sqlite3.Error) as exc:
        return errored("published", exc)

    found: list[tuple[str, str, str, dt.datetime, dict]] = []  # (host, service location key, id, newest, ctx)
    for (project, date, name), ent in projects.items():
        found.append(("minio-projects", f"minio-projects|{project}|{date}|{name}",
                      f"minio-projects:{project}/{date}/{name}", ent["newest"],
                      {"project": project, "url_date": date, "name": name, "files": ent["files"]}))
    for (name, sha), ent in share.items():
        found.append(("minio-share", f"minio-share|{sha}|{name}", f"minio-share:{name}@{sha[:12]}", ent["newest"],
                      {"name": name, "share_token_sha256": sha[:12] + "...", "files": ent["files"]}))
    for (slug, name), ent in private.items():
        found.append(("minio-private", f"minio-private|{slug}||{name}", f"minio-private:{slug}/{name}", ent["newest"],
                      {"project": slug, "name": name, "files": ent["files"]}))
    for vid in videos:
        updated, name = parse_ts(vid.get("updated")), vid.get("name")
        if name and not updated:
            bad_mtime["r2-video"] += 1
        if name and updated:
            found.append(("r2-video", f"r2-video|{name}", f"r2-video:{name}", updated,
                          {"name": name, "kind": vid.get("kind", "video")}))

    misses, pending, pre_cutover = [], 0, 0
    by_host, expected_by_host, by_class = Counter(), Counter(), Counter()
    for host, loc_key, mid, newest, ctx in found:
        if newest <= cutover:
            pre_cutover += 1
            continue
        expected_by_host[host] += 1
        if newest > grace:
            pending += 1
            continue
        row = locations.get(loc_key)
        if row is None or row[0] not in last_ledger:
            cls, suffix = "direct_write", ""
        elif row[1]:
            written = last_ledger[row[0]]
            if written is not None and written > grace:
                pending += 1  # the delete just landed: its objects may still be going away
                continue
            cls, suffix = "present_after_delete", "#after-delete"
        else:
            written = last_ledger[row[0]]
            if written is not None and newest <= written + slack:
                continue  # covered
            cls, suffix = "write_after_ledger", "#after-ledger"  # also a ledger time nobody can read
        by_host[host] += 1
        by_class[cls] += 1
        misses.append({"id": mid + suffix, "age_s": age_s(newest, now), "host": host, "class": cls, **ctx})
    # A key outside the bucket's layout, newer than the lock, is a direct write that the layout-keyed audit above
    # cannot see (it has no location to look up): every one is a miss once it is past grace, whatever its shape.
    strays = [("minio-projects", f"minio-projects:{group}#nonstandard", ent["newest"], {"objects": ent["count"]})
              for group, ent in nonstandard_found.items()]
    strays += [(r["host"], f"{r['host']}:stray@{r['digest']}#nonstandard", r["newest"], {}) for r in stray_rows]
    for host, mid, newest, ctx in strays:
        if newest > grace:
            pending += 1
            continue
        by_host[host] += 1
        by_class["direct_write_nonstandard"] += 1
        misses.append({"id": mid, "age_s": age_s(newest, now), "host": host, "class": "direct_write_nonstandard", **ctx})
    leg["expected"] = sum(expected_by_host.values())
    leg["pending_in_grace"] = pending
    leg["detail"] = {"cutover_utc": cutover.isoformat(timespec="seconds"), "service_locations": len(locations),
                     "pre_cutover_locations": pre_cutover, "expected_by_host": dict(expected_by_host),
                     "missing_by_host": dict(by_host), "missing_by_class": dict(by_class),
                     "nonstandard_layout_objects_after_cutover": {
                         "projects": nonstandard, "share": stray["share"], "private": stray["private"]},
                     "unparseable_mtime_objects": dict(bad_mtime)}
    return finish_leg(leg, misses, a.max_list)


# ----------------------------------------------------------------------------- leg: sidecar

def hold_stage(record: dict) -> str:
    src_type = ((record.get("source_event") or {}).get("type") or "")
    if src_type.endswith("tool.completed"):
        return "sidecar_hold_tool_write"
    if src_type.endswith("conversation.turn.completed"):
        return "sidecar_hold_reply"
    return "sidecar_hold_other"


ANSWERED_STATES = ("published", "duplicate", "superseded")


def leg_sidecar(src: Sources, now: dt.datetime, a) -> dict:
    """Captures against the commands the sidecar sent (story 5.2).

    The sidecar sends `artifact.create` commands, so its leg compares what it
    captured with what it commanded and what the service ledger answered:
    unresolved holds; commands still awaiting a terminal reply (or out of
    resends); commands the service rejected; captures that never became a
    command; answered commands the service ledger has no row for. A db from
    before the migration (no `command_id` column) holds only legacy rows and
    contributes nothing but its holds."""
    leg = new_leg("sidecar")
    grace = now - dt.timedelta(minutes=a.grace_minutes)
    try:
        with contextlib.closing(src.sqlite_ro(a.sidecar_db)) as conn:
            holds = conn.execute("select hold_id, record_json, held_at from holds where resolution is null").fetchall()
            columns = {r[1] for r in conn.execute("pragma table_info(outbox)")}
            migrated = "command_id" in columns
            if migrated:
                outbox = conn.execute(
                    "select event_id, command_id, artifact_id, revision, created_at, attempts, published_at, "
                    "last_error, reply_state, fact_id from outbox").fetchall()
            else:
                outbox = []
            artifacts = conn.execute("select artifact_id, revision, created_at from artifacts").fetchall()
        answered_ids: list[str] = []
        ledger_ids: set[str] = set()
        if migrated:
            answered_ids = [r["command_id"] for r in outbox
                            if r["command_id"] and r["reply_state"] in ANSWERED_STATES]
            with contextlib.closing(src.sqlite_ro(a.service_db)) as svc:
                ledger_ids = {str(r[0]).lower() for r in svc.execute("select command_id from ledger")}
    except (SourceError, sqlite3.Error) as exc:
        return errored("sidecar", exc)

    misses, pending = [], 0
    stage_ages: dict[str, list[int]] = defaultdict(list)
    for row in holds:
        try:
            record = json.loads(row["record_json"])
        except ValueError:
            record = {}
        stage = hold_stage(record)
        held = parse_ts(row["held_at"])
        stage_ages[stage].append(age_s(held, now) or 0)
        if held and held > grace:
            pending += 1
            continue
        misses.append({"id": f"sidecar-hold:{row['hold_id']}", "age_s": age_s(held, now), "stage": stage,
                       "title": record.get("title"), "reason": (record.get("reason") or "")[:90],
                       "source_event_id": (record.get("source_event") or {}).get("id")})

    commands = [r for r in outbox if r["command_id"]]
    awaiting = [r for r in commands if r["reply_state"] is None]
    exhausted = [r for r in awaiting if (r["attempts"] or 0) >= OUTBOX_MAX_ATTEMPTS]
    rejected = [r for r in commands if r["reply_state"] == "rejected"]
    for r in awaiting:
        stage = "sidecar_outbox_exhausted" if r in exhausted else "sidecar_outbox_pending"
        created_at = parse_ts(r["created_at"])
        stage_ages[stage].append(age_s(created_at, now) or 0)
        if created_at and created_at > grace:
            pending += 1
            continue
        misses.append({"id": f"sidecar-command:{r['command_id']}", "age_s": age_s(created_at, now),
                       "stage": stage, "attempts": r["attempts"], "last_error": (r["last_error"] or "")[:90]})
    for r in rejected:
        created_at = parse_ts(r["created_at"])
        stage_ages["sidecar_command_rejected"].append(age_s(created_at, now) or 0)
        if created_at and created_at > grace:
            pending += 1
            continue
        misses.append({"id": f"sidecar-rejected:{r['command_id']}", "age_s": age_s(created_at, now),
                       "stage": "sidecar_command_rejected", "last_error": (r["last_error"] or "")[:90]})
    # A capture is a miss when no outbox row (command or legacy) carries its (artifact_id, revision).
    covered = {(r["artifact_id"], r["revision"]) for r in outbox}
    uncommanded = 0
    if migrated:
        for r in artifacts:
            if (r["artifact_id"], r["revision"]) in covered:
                continue
            created_at = parse_ts(r["created_at"])
            stage_ages["sidecar_capture_without_command"].append(age_s(created_at, now) or 0)
            if created_at and created_at > grace:
                pending += 1
                continue
            uncommanded += 1
            misses.append({"id": f"sidecar-capture:{r['artifact_id']}@{r['revision']}",
                           "age_s": age_s(created_at, now), "stage": "sidecar_capture_without_command"})
    # An answered command the service has no ledger row for: the reply and the ledger disagree.
    missing_ledger = 0
    for r in commands:
        if r["reply_state"] in ANSWERED_STATES and str(r["command_id"]).lower() not in ledger_ids:
            missing_ledger += 1
            stage_ages["sidecar_command_not_in_ledger"].append(age_s(parse_ts(r["created_at"]), now) or 0)
            misses.append({"id": f"sidecar-ledger:{r['command_id']}", "age_s": age_s(parse_ts(r["created_at"]), now),
                           "stage": "sidecar_command_not_in_ledger", "state": r["reply_state"]})
    legacy = sum(1 for r in outbox if r["reply_state"] == "legacy")
    leg["expected"] = len(commands) + len(holds)
    leg["pending_in_grace"] = pending
    leg["stages"] = {k: {"count": len(v), "oldest_age_seconds": max(v)} for k, v in stage_ages.items()}
    leg["detail"] = {"unresolved_holds": len(holds), "migrated": migrated, "commands": len(commands),
                     "commands_awaiting": len(awaiting) - len(exhausted), "commands_exhausted": len(exhausted),
                     "commands_rejected": len(rejected),
                     "commands_deduped": sum(1 for r in commands if r["reply_state"] == "deduped"),
                     "commands_answered": len(answered_ids), "captures_without_command": uncommanded,
                     "answered_missing_from_ledger": missing_ledger, "legacy_rows": legacy,
                     "artifacts_rows": len(artifacts)}
    return finish_leg(leg, misses, a.max_list)


# ----------------------------------------------------------------------------- leg: vault

def leg_vault(src: Sources, now: dt.datetime, a) -> dict:
    leg = new_leg("vault")
    grace = now - dt.timedelta(minutes=a.grace_minutes)
    try:
        with contextlib.closing(src.sqlite_ro(a.vault_db)) as conn:
            projected = {str(r[0]).lower() for r in conn.execute("select event_id from projections")}
            holds = {str(r["event_id"]).lower(): dict(r) for r in conn.execute(
                "select event_id, kind, reason, held_at, resolution from holds")}
        acknowledged = {k.lower(): v for k, v in load_acknowledged(a.acknowledged, "vault_facts").items()}
        # Every recorded fact, not only those older than grace: a projected NEWER fact supersedes an older one
        # whatever its own age. Grace is applied below.
        events = src.psql_rows(
            "select row_to_json(t) from (select id::text as id, time, data->'project'->>'slug' as project, "
            "data->'origin'->>'basis' as basis, data->'artifact'->>'host' as host, "
            "data->'artifact'->>'artifact_id' as artifact_id from events "
            f"where type = {sql_str(PUBLISHED_TYPE)}) t")
    except (SourceError, sqlite3.Error) as exc:
        return errored("vault", exc)

    # The newest PROJECTED fact time per artifact_id: anything older at that location is covered by it.
    newest_projected: dict[str, dt.datetime] = {}
    for ev in events:
        t, aid = parse_ts(ev.get("time")), ev.get("artifact_id")
        if aid and t is not None and str(ev["id"]).lower() in projected:
            newest_projected[aid] = max(t, newest_projected.get(aid, t))

    misses, by_class, by_host = [], Counter(), Counter()
    stage_ages: dict[str, list[int]] = defaultdict(list)
    expected = superseded = pending = 0
    acked: dict[str, str] = {}
    for ev in events:
        etime = parse_ts(ev.get("time"))
        if etime is not None and etime >= grace:
            pending += 1
            continue
        expected += 1
        eid = str(ev["id"]).lower()
        if eid in projected:
            continue
        if eid in acknowledged:  # shown in the detail, never a miss
            acked[eid] = acknowledged[eid]
            continue
        newer = newest_projected.get(ev.get("artifact_id") or "")
        if newer is not None and etime is not None and newer >= etime:
            superseded += 1
            continue
        hold = holds.get(eid)
        if hold and hold["resolution"] is None:
            cls = "unresolved_hold"
            stage = "vault_hold_" + re.sub(r"[^a-z0-9_]", "_", (hold["kind"] or "other").lower())
            since = parse_ts(hold["held_at"]) or etime
        elif hold:
            cls, stage, since = "resolved_hold_unprojected", "vault_untraced", etime
        else:
            cls, stage, since = "no_trace", "vault_untraced", etime
        by_class[cls] += 1
        by_host[ev.get("host") or "unknown"] += 1
        stage_ages[stage].append(age_s(since, now) or 0)
        misses.append({"id": f"vault:{eid}", "age_s": age_s(since, now), "class": cls,
                       "project": ev.get("project"), "basis": ev.get("basis"), "host": ev.get("host"),
                       "reason": (hold or {}).get("reason", "")[:90] or None})
    leg["expected"] = expected
    leg["pending_in_grace"] = pending
    leg["stages"] = {k: {"count": len(v), "oldest_age_seconds": max(v)} for k, v in stage_ages.items()}
    leg["detail"] = {"published_facts_before_grace": expected, "projections": len(projected),
                     "superseded": superseded, "acknowledged": len(acked), "acknowledged_facts": acked,
                     "missing_by_class": dict(by_class), "missing_by_host": dict(by_host)}
    return finish_leg(leg, misses, a.max_list)


# ----------------------------------------------------------------------------- leg: vault_created

def leg_vault_created(src: Sources, now: dt.datetime, a) -> dict:
    """The vault sink's CREATED input, still live until story 5.2 retires it: every recorded
    `artifact.created` fact older than grace must be projected or carry a hold. The `vault` leg
    measures the published input only (since 2026-12-05), so this one keeps the created input
    measured: a created fact that vanished, or sits in an unresolved hold, is a miss here."""
    leg = new_leg("vault_created")
    grace = now - dt.timedelta(minutes=a.grace_minutes)
    try:
        with contextlib.closing(src.sqlite_ro(a.vault_db)) as conn:
            projected = {str(r[0]).lower() for r in conn.execute("select event_id from projections")}
            holds = {str(r["event_id"]).lower(): dict(r) for r in conn.execute(
                "select event_id, kind, reason, held_at, resolution from holds")}
        acknowledged = {k.lower(): v for k, v in load_acknowledged(a.acknowledged, "vault_created_facts").items()}
        events = src.psql_rows(
            "select row_to_json(t) from (select id::text as id, time, data->'project'->>'slug' as project, "
            "data->'origin'->>'basis' as basis from events "
            f"where type = {sql_str(CREATED_TYPE)} and time < {sql_str(grace.isoformat())}) t")
    except (SourceError, sqlite3.Error) as exc:
        return errored("vault_created", exc)

    misses, by_class = [], Counter()
    stage_ages: dict[str, list[int]] = defaultdict(list)
    acked: dict[str, str] = {}
    for ev in events:
        eid = str(ev["id"]).lower()
        if eid in projected:
            continue
        if eid in acknowledged:
            acked[eid] = acknowledged[eid]
            continue
        hold = holds.get(eid)
        etime = parse_ts(ev.get("time"))
        if hold and hold["resolution"] is None:
            cls = "unresolved_hold"
            stage = "vault_created_hold_" + re.sub(r"[^a-z0-9_]", "_", (hold["kind"] or "other").lower())
            since = parse_ts(hold["held_at"]) or etime
        elif hold:
            cls, stage, since = "resolved_hold_unprojected", "vault_created_untraced", etime
        else:
            cls, stage, since = "no_trace", "vault_created_untraced", etime
        by_class[cls] += 1
        stage_ages[stage].append(age_s(since, now) or 0)
        misses.append({"id": f"vault_created:{eid}", "age_s": age_s(since, now), "class": cls,
                       "project": ev.get("project"), "basis": ev.get("basis"),
                       "reason": (hold or {}).get("reason", "")[:90] or None})
    leg["expected"] = len(events)
    leg["stages"] = {k: {"count": len(v), "oldest_age_seconds": max(v)} for k, v in stage_ages.items()}
    leg["detail"] = {"created_events_before_grace": len(events), "projections": len(projected),
                     "acknowledged": len(acked), "acknowledged_facts": acked,
                     "missing_by_class": dict(by_class)}
    return finish_leg(leg, misses, a.max_list)


# ----------------------------------------------------------------------------- leg: hook

def record_key(row: dict) -> str:
    """Where the CLI keeps its record of this call: the claude session (invocation_id) or the hermes profile."""
    return (row.get("session") if row.get("cli") == "claude" else row.get("profile") if row.get("cli") == "hermes"
            else "") or ""


def hook_records(src: "Sources", unpaired: list[dict]) -> dict:
    """{(cli, key): records | None} for the unpaired calls' sessions, at most HOOK_RECORD_GROUP_CAP of them,
    oldest session first by its oldest call; a group past the cap is absent from the result (not read)."""
    groups: dict[tuple[str, str], set[str]] = defaultdict(set)
    first: dict[tuple[str, str], str] = {}
    for r in unpaired:
        key = record_key(r)
        if r.get("cli") in RECORD_CLIS and key:
            groups[(r["cli"], key)].add(r["call_id"])
            first[(r["cli"], key)] = min(first.get((r["cli"], key), "~"), str(r.get("time") or "~"))
    order = sorted(groups, key=lambda g: (first[g], g))[:HOOK_RECORD_GROUP_CAP]
    return {g: src.tool_records(g[0], g[1], groups[g]) for g in order}


def classify_unpaired(row: dict, looked_up: dict) -> tuple[bool, str]:
    """(abandoned, reason). Abandoned only when the CLI's own record says the call ended in an error (user
    rejected, interrupted, a hook deny, a failed patch): it wrote nothing, so no completed event is owed. A call
    that ran, has no result, has no record on this host, or belongs to a CLI without a reader is a miss."""
    cli = row.get("cli") or "unknown"
    host = (row.get("host") or "").strip()
    if host and host.split(".")[0] != socket.gethostname().split(".")[0]:
        return False, f"remote host {host}"
    if cli not in RECORD_CLIS:
        return False, f"no record reader for {cli}"
    key = record_key(row)
    if not key:
        return False, "session unknown" if cli == "claude" else "profile unknown"
    if (cli, key) not in looked_up:
        return False, f"{cli} record not read (over the cap of {HOOK_RECORD_GROUP_CAP} sessions per run)"
    records = looked_up[(cli, key)]
    if records is None:
        where = f"transcript for session {key}" if cli == "claude" else f"state.db for profile {key}"
        return False, f"no {cli} {where} on this host"
    rec = records.get(row.get("call_id"))
    if rec is None:
        return False, f"{cli} record has no result for the call (the agent may have died mid-call)"
    if rec["is_error"]:
        return True, f"{cli} record: refused or failed, wrote nothing: {rec['text']}"
    return False, f"{cli} record: the call ran; its completed event was lost"


def hook_budget(rate: float, expected: int) -> int:
    """Unpaired calls a CLI may carry and still count as clean: floor(rate * its write requests)."""
    return max(0, math.floor(rate * expected + 1e-9))


def leg_clean(leg: dict) -> bool:
    """The single definition of a clean leg: evaluated, and no miss or only a tolerated (within budget) one."""
    return leg.get("status") == "ok" and (not leg.get("missing") or bool(leg.get("tolerated")))


# A hermes call made inside an execute_code script BEFORE the DW-56 fix went live: hermes passed no native id (the
# adapter synthesized a sha1 prefix of session + tool + input, services/agent-hooks/clients/hermes.py _tool_call_id)
# and suppressed its post_tool_call, so it could never pair. Both markers are required, so a shape change fails
# toward a miss. Hermes a4a21828208 gives such a call `<outer id>#nested-<n>` on both hooks, so from
# HOOK_NESTED_CUTOFF (that build live in the gateway) a nested call is measured like any call
# (detail.nested_measured) and an old-shape row past the cutoff is a miss, not an exclusion.
HOOK_NESTED_CUTOFF = dt.datetime(2026, 12, 5, 20, 45, tzinfo=dt.timezone.utc)  # gateway restarted on a4a21828208 at 20:44:03Z
HOOK_NESTED_ID_MARK = "#nested-"


def hook_nested_sql(cutoff: dt.datetime) -> str:
    return ("(r.actor->>'cli' = 'hermes' and r.data->>'tool_call_id' ~ '^[0-9a-f]{32}$' "
            "and r.data->'payload'->'extra'->>'tool_call_id' = '' "
            f"and r.time < {sql_str(cutoff.isoformat())})")


HOOK_TARGET_SQL = ("coalesce(r.data->'arguments'->>'file_path', r.data->'arguments'->>'notebook_path', "
                   "r.data->'arguments'->>'path', r.data->'payload'->'tool_input'->>'path')")


def hook_sql(since: dt.datetime, grace: dt.datetime, nested_cutoff: dt.datetime | None = None) -> str:
    """The hook leg's one query. Set based: the completed (call id, session) pairs of the window are collected
    once and hash joined. The earlier correlated `exists(... c.data @> jsonb_build_object(...))` ran a detoasting
    scan of every completed row after each request (234 s on the 43 GB events table, past the 180 s client
    timeout); this form takes ~2 s. Pairing on the session too means an id reused elsewhere cannot mask a loss
    (requested and completed carry the same invocation_id for every paired claude and hermes call)."""
    tools = ",".join(sql_str(t) for t in WRITE_FAMILY)
    return (
        "with req as (select r.id::text as id, r.time, r.actor->>'cli' as cli, r.data->>'tool_name' as tool, "
        "r.data->>'tool_call_id' as call_id, coalesce(r.data->>'invocation_id', '') as session, "
        f"{HOOK_TARGET_SQL} as target, r.data->'payload'->>'profile' as profile, "
        "coalesce(r.data->>'hostname', r.data->>'host') as host, "
        f"coalesce({hook_nested_sql(nested_cutoff or HOOK_NESTED_CUTOFF)}, false) as nested "
        "from events r where r.type = 'bloodbank.agent.tool.requested' "
        f"and r.time > {sql_str(since.isoformat())} and r.time < {sql_str(grace.isoformat())} "
        f"and lower(r.data->>'tool_name') in ({tools}) and coalesce(r.data->>'tool_call_id', '') <> ''), "
        "done as materialized (select distinct c.data->>'tool_call_id' as call_id, "
        "coalesce(c.data->>'invocation_id', '') as session from events c "
        "where c.type = 'bloodbank.agent.tool.completed' and c.time >= (select min(time) from req)) "
        "select row_to_json(t) from (select req.id, req.time, req.cli, req.tool, req.call_id, req.session, "
        "req.target, req.profile, req.host, req.nested, (done.call_id is not null) as done from req "
        "left join done on done.call_id = req.call_id and done.session = req.session) t")


def leg_hook(src: Sources, now: dt.datetime, a) -> dict:
    leg = new_leg("hook")
    since = now - dt.timedelta(hours=a.hook_hours)
    grace = now - dt.timedelta(minutes=a.grace_minutes)
    try:
        rows = src.psql_rows(hook_sql(since, grace))
    except SourceError as exc:
        return errored("hook", exc)
    per_cli, missing_cli, nested = Counter(), Counter(), Counter()
    unpaired, nested_measured = [], 0
    for r in rows:
        if r.get("nested"):
            nested[r.get("tool") or "unknown"] += 1
            continue
        per_cli[r.get("cli") or "unknown"] += 1
        nested_measured += HOOK_NESTED_ID_MARK in (r.get("call_id") or "")
        if not r.get("done"):
            unpaired.append(r)
    looked_up = hook_records(src, unpaired)
    misses, abandoned_cli, sample = [], Counter(), []
    for r in unpaired:
        cli = r.get("cli") or "unknown"
        requested = parse_ts(r.get("time"))
        gone, reason = classify_unpaired(r, looked_up)
        entry = {"id": f"hook:{r['call_id']}", "age_s": age_s(requested, now), "cli": r.get("cli"),
                 "tool": r.get("tool"), "target": r.get("target"), "reason": reason}
        if gone:
            abandoned_cli[cli] += 1
            if len(sample) < ABANDONED_SAMPLE_CAP:
                sample.append(entry)
            continue
        missing_cli[cli] += 1
        misses.append(entry)
    leg["expected"] = sum(per_cli.values())
    allowed_by_cli = {cli: hook_budget(a.hook_unpaired_budget, n) for cli, n in per_cli.items()}
    # Over budget: more misses than the CLI's own allowance, or a CLI none of whose calls paired (total loss).
    over = {cli: n for cli, n in missing_cli.items()
            if n > allowed_by_cli.get(cli, 0) or n + abandoned_cli[cli] >= per_cli.get(cli, 0)}
    leg["detail"] = {"hook_hours": a.hook_hours, "requested_by_cli": dict(per_cli),
                     "unpaired_by_cli": dict(missing_cli), "abandoned_count": sum(abandoned_cli.values()),
                     "abandoned_by_cli": dict(abandoned_cli), "abandoned": sample,
                     "nested_unpairable": sum(nested.values()), "nested_unpairable_by_tool": dict(nested),
                     "nested_cutoff": HOOK_NESTED_CUTOFF.isoformat(), "nested_measured": nested_measured,
                     "records_read": len(looked_up), "budget": a.hook_unpaired_budget,
                     "allowed": sum(allowed_by_cli.values()), "allowed_by_cli": allowed_by_cli,
                     "over_budget_by_cli": over}
    finish_leg(leg, misses, a.max_list)
    leg["tolerated"] = leg["missing"] > 0 and not over
    return leg


# ----------------------------------------------------------------------------- leg: command

def epoch_ts(value) -> dt.datetime | None:
    """bus.py spool times are epoch seconds."""
    try:
        return dt.datetime.fromtimestamp(float(value), dt.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def reply_error_code(reply_json) -> str | None:
    try:
        err = (json.loads(reply_json).get("data") or {}).get("error") or {}
        return str(err.get("code"))[:60] if err.get("code") else None
    except (ValueError, TypeError, AttributeError):
        return None


def reply_event_ids(reply_json) -> list[str]:
    """``data.event_ids`` of a stored reply envelope: the fact ids the command answered with, which is
    the only record of the fact for a command whose outbox insert was ignored (a second key that landed
    on an existing fact id, or a duplicate). Empty when absent or unreadable."""
    try:
        ids = (json.loads(reply_json).get("data") or {}).get("event_ids")
    except (ValueError, TypeError, AttributeError):
        return []
    return [str(i).lower() for i in ids if isinstance(i, str)] if isinstance(ids, list) else []


def candystore_fact_ids(src: Sources, ids: list[str]) -> set[str]:
    """Which of these (uuid-checked) ids are bloodbank.project.artifact.published events in Candystore.

    Always asks at least once (a nil uuid when there is nothing to look up), so an unreadable
    Candystore turns the leg to `error` instead of reading clean."""
    safe = sorted({i for i in ids if UUID_RE.fullmatch(i)}) or [NIL_UUID]
    found: set[str] = set()
    for start in range(0, len(safe), FACT_CHUNK):
        chunk = ",".join(sql_str(i) for i in safe[start:start + FACT_CHUNK])
        rows = src.psql_rows(
            "select row_to_json(t) from (select id::text as id from events "
            f"where type = {sql_str(PUBLISHED_TYPE)} and id::text in ({chunk})) t")
        found.update(str(r.get("id")) for r in rows)
    return found


def load_acknowledged(path: Path, section: str = "command_ledger") -> dict:
    """{id: reason} for one section of the acknowledgment file: `command_ledger` (command ids, the command
    leg) or `vault_facts` (fact ids that can never project, the vault leg). A missing file is empty; a
    malformed one is an error, never silently ignored (that would hide every acknowledgment and every
    real miss behind it). `command_ledger` must be present once the file exists; `vault_facts`, `vault_created_facts` (the
    created input's own list) and `command_rejected` (refused command ids) are optional."""
    try:
        doc = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SourceError(f"acknowledgment file {path} unreadable: {exc}") from exc
    rows = doc.get(section) if isinstance(doc, dict) else None
    if rows is None and section in ("vault_facts", "vault_created_facts", "command_rejected") and isinstance(doc, dict):
        return {}
    if not isinstance(rows, dict) or not all(isinstance(k, str) and isinstance(v, str) and v.strip()
                                             for k, v in rows.items()):
        raise SourceError(f"acknowledgment file {path}: expected {{\"{section}\": {{<id>: <reason>}}}}")
    return rows


def leg_command(src: Sources, now: dt.datetime, a) -> dict:
    leg = new_leg("command")
    grace = now - dt.timedelta(minutes=a.grace_minutes)
    cutoff = now - dt.timedelta(days=a.window_days)
    try:
        with contextlib.closing(src.sqlite_ro(a.service_db)) as conn:
            ledger = conn.execute(
                "select command_id, idempotency_key, state, final, updated_at, reply_json from ledger").fetchall()
            outbox = conn.execute("select event_id, command_id, created_at, published_at from outbox").fetchall()
            dead_letters = conn.execute("select count(*) from dead_letter").fetchone()[0]
        spool = src.command_spool(a.command_spool)
        acknowledged = load_acknowledged(a.acknowledged)
        acked_refusals = load_acknowledged(a.acknowledged, "command_rejected")
        in_scope = [r for r in ledger if not r["final"] or (u := parse_ts(r["updated_at"])) is None or u >= cutoff]
        event_id_of = {r["command_id"]: r["event_id"] for r in outbox}
        published = [r for r in in_scope if r["state"] == "published"]
        # Candystore's id::text is lowercase; the contract accepts an uppercase uuid from a producer.
        # The fact a command answered with is named by its own reply (data.event_ids); a command with no
        # outbox row of its own still has one. The outbox row, then the idempotency key, are the fallbacks
        # for a reply that names none (an old row); the key only equals the fact id for a non-video.
        fact_ids = {}
        for r in published:
            ids = reply_event_ids(r["reply_json"])
            if not ids:
                ids = [str(event_id_of.get(r["command_id"]) or r["idempotency_key"]).lower()]
            fact_ids[r["command_id"]] = ids
        present = candystore_fact_ids(src, sorted({i for ids in fact_ids.values() for i in ids}))
    except (SourceError, sqlite3.Error) as exc:
        return errored("command", exc)

    misses, pending = [], 0

    def judge(miss_id: str, when: dt.datetime | None, **ctx) -> None:
        nonlocal pending
        if when is not None and when > grace:
            pending += 1
            return
        misses.append({"id": miss_id, "age_s": age_s(when, now), **ctx})

    non_final, acked = 0, {}
    for r in ledger:
        if not r["final"]:
            non_final += 1
            if r["command_id"] in acknowledged:  # shown in the detail, never a miss
                acked[r["command_id"]] = acknowledged[r["command_id"]]
                continue
            judge(f"command-ledger:{r['command_id']}", parse_ts(r["updated_at"]), state=r["state"],
                  error_code=reply_error_code(r["reply_json"]))
    non_uuid = 0
    for r in published:
        ids = fact_ids[r["command_id"]]
        if not all(UUID_RE.fullmatch(i) for i in ids):
            non_uuid += 1
        if any(i in present for i in ids):
            continue
        judge(f"command-fact:{r['command_id']}", parse_ts(r["updated_at"]), state=r["state"],
              fact_id=ids[0])
    for r in outbox:
        if r["published_at"] is None:
            judge(f"command-outbox:{r['event_id']}", parse_ts(r["created_at"]), command_id=r["command_id"])
    # A refusal the sending run reported itself (exit 1, no URL) is the policy working: no artifact was
    # promised, so none is missing. Only one that arrived after `pending` left a dead URL behind. A record
    # written before the client kept `answered` counts as a miss.
    refused_live = Counter(rec["code"] for rec in spool["rejected"] if rec["answered"])
    for rec in spool["rejected"]:
        if rec["answered"] or rec["command_id"] in acked_refusals:
            continue
        judge(f"command-rejected:{rec['command_id']}", epoch_ts(rec["rejected_at"]), error_code=rec["code"])
    for ent in spool["pending"]:
        judge(f"command-pending:{ent['command_id']}", epoch_ts(ent["spooled_at"]), sends=ent["sends"],
              last_state=ent["last_state"])

    leg["expected"] = len(in_scope)
    leg["pending_in_grace"] = pending
    leg["detail"] = {"window_days": a.window_days, "ledger_rows": len(ledger),
                     "ledger_states": dict(Counter(r["state"] for r in ledger)), "non_final": non_final,
                     "acknowledged_non_final": acked,
                     "dead_letters": dead_letters, "published_checked": len(published),
                     "non_uuid_fact_ids": non_uuid,
                     "outbox_unpublished": sum(1 for r in outbox if r["published_at"] is None),
                     "spool_pending": len(spool["pending"]), "spool_rejected": len(spool["rejected"]),
                     "spool_rejected_answered": dict(refused_live),
                     "acknowledged_rejected": {rec["command_id"]: acked_refusals[rec["command_id"]]
                                               for rec in spool["rejected"] if rec["command_id"] in acked_refusals},
                     "unreadable_spool_files": spool["unreadable"]}
    return finish_leg(leg, misses, a.max_list)


LEG_FUNCS = {"published": leg_published, "sidecar": leg_sidecar, "vault": leg_vault,
             "vault_created": leg_vault_created, "hook": leg_hook, "command": leg_command}


# ----------------------------------------------------------------------------- report / metrics

def build_report(src: Sources, now: dt.datetime, a) -> dict:
    legs = {}
    for name in a.legs:
        try:
            legs[name] = LEG_FUNCS[name](src, now, a)
        except Exception as exc:  # a leg bug must not hide the other legs
            legs[name] = errored(name, exc)
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "grace_minutes": a.grace_minutes,
        "window_days": a.window_days,
        "ok": all(leg_clean(l) for l in legs.values()),
        "legs": legs,
    }


def render_metrics(report: dict, now: dt.datetime, streak: dict | None = None) -> str:
    out = []

    def block(name: str, help_text: str, rows: list[tuple[str, float]], typ="gauge") -> None:
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {typ}")
        out.extend(f"{name}{lbl} {val}" for lbl, val in rows)

    legs = report["legs"]
    ok_legs = {n: l for n, l in legs.items() if l["status"] == "ok"}
    block("artifact_parity_missing", "Items that exist at the source but never reached the bus or the next stage, older than grace.",
          [(f'{{leg="{n}"}}', l["missing"]) for n, l in ok_legs.items()])
    block("artifact_parity_leg_tolerated", "1 when the leg has misses but within its budget (counted clean for the streak, exit and alerts).",
          [(f'{{leg="{n}"}}', 1 if l.get("tolerated") else 0) for n, l in ok_legs.items()])
    block("artifact_parity_expected", "Items the leg expected to find downstream (denominator).",
          [(f'{{leg="{n}"}}', l["expected"]) for n, l in ok_legs.items()])
    block("artifact_parity_pending", "Items not yet reconciled but younger than the grace window.",
          [(f'{{leg="{n}"}}', l["pending_in_grace"]) for n, l in ok_legs.items()])
    block("artifact_parity_oldest_missing_age_seconds", "Age of the oldest miss per leg (0 when none).",
          [(f'{{leg="{n}"}}', l["oldest_missing_age_seconds"] or 0) for n, l in ok_legs.items()])
    block("artifact_parity_leg_up", "1 when the leg was evaluated, 0 when a source could not be read.",
          [(f'{{leg="{n}"}}', 1 if l["status"] == "ok" else 0) for n, l in legs.items()])
    stages: dict[str, dict] = {s: {"count": 0, "oldest_age_seconds": 0} for s in STAGES}
    for l in ok_legs.values():
        stages.update({k: v for k, v in l.get("stages", {}).items()})
    block("artifact_hold_oldest_age_seconds", "Age of the oldest unresolved hold or stuck row per pipeline stage.",
          [(f'{{stage="{s}"}}', v["oldest_age_seconds"]) for s, v in sorted(stages.items())])
    block("artifact_hold_count", "Unresolved holds or stuck rows per pipeline stage.",
          [(f'{{stage="{s}"}}', v["count"]) for s, v in sorted(stages.items())])
    block("artifact_parity_last_run_timestamp_seconds", "Unix time of the last reconciler run.",
          [("", int(now.timestamp()))])
    streak = streak or empty_streak()
    full_run_at = parse_ts(streak.get("last_full_run"))
    if full_run_at is not None:  # absent until a full run completed, so ArtifactParityStale can see "never"
        block("artifact_parity_last_full_run_timestamp_seconds",
              "Unix time of the last run that covered every leg (the streak's own clock).",
              [("", int(full_run_at.timestamp()))])
    block("artifact_parity_zero_streak_days", "Days every parity leg has been clean (0 when the streak is not running).",
          [("", round(streak_days(streak.get("zero_since"), now), 4))])
    block("artifact_parity_leg_zero_streak_days", "Days this leg has been clean (0 when its streak is not running).",
          [(f'{{leg="{n}"}}', round(streak_days(streak["legs"].get(n, {}).get("zero_since"), now), 4))
           for n in ALL_LEGS])
    block("artifact_parity_zero_streak_resets_total", "Times a running zero streak was reset by a miss or a blind leg.",
          [("", safe_int(streak.get("resets")))], typ="counter")
    return "\n".join(out) + "\n"


def atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ----------------------------------------------------------------------------- zero streak

STREAK_FILE = "streak.json"


def empty_streak() -> dict:
    return {"version": 1, "zero_since": None, "last_full_run": None,
            "legs": {n: {"zero_since": None, "last_ok": None} for n in ALL_LEGS},
            "resets": 0, "reset_alerted": 0, "last_reset_at": None, "last_reset_streak_days": None,
            "last_reset_legs": []}


def safe_int(value) -> int:
    """A counter read from disk: an int, or 0 for anything else (a corrupt or hand-edited field)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def unreadable_streak(now: dt.datetime) -> dict:
    """The state file exists but cannot be trusted: the streak restarts and that is a reset, so the ntfy and
    the Prometheus counter say so (a silent fresh start would hide that a running soak was lost)."""
    out = empty_streak()
    out.update(resets=1, reset_alerted=0, last_reset_at=now.isoformat(timespec="seconds"),
               last_reset_legs=["state-unreadable"])
    return out


def load_streak(path: Path, now: dt.datetime | None = None) -> dict:
    """Stored streak state. A missing file is an empty streak (0 days, 0 resets); one that exists but is
    unreadable or not an object is an empty streak that counts as a reset (`unreadable_streak`)."""
    now = now or now_utc()
    try:
        raw = Path(path).read_text()
    except FileNotFoundError:
        return empty_streak()
    except OSError:
        return unreadable_streak(now)
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        return unreadable_streak(now)
    if not isinstance(doc, dict):
        return unreadable_streak(now)
    out = empty_streak()
    for key in out:
        if key != "legs" and key in doc:
            out[key] = doc[key]
    out["resets"], out["reset_alerted"] = safe_int(out["resets"]), safe_int(out["reset_alerted"])
    if not isinstance(out["last_reset_legs"], list):
        out["last_reset_legs"] = []
    for name, ent in (doc.get("legs") or {}).items() if isinstance(doc.get("legs"), dict) else []:
        if isinstance(ent, dict):
            out["legs"][name] = {"zero_since": ent.get("zero_since"), "last_ok": ent.get("last_ok")}
    return out


def streak_days(zero_since, now: dt.datetime) -> float:
    start = parse_ts(zero_since)
    return 0.0 if start is None else max(0.0, (now - start).total_seconds() / 86400)


def update_streak(streak: dict, report: dict, now: dt.datetime, max_gap_hours: float) -> dict:
    """Advance the per-leg and overall zero streak from one run that covered every leg (mutates, returns it)."""
    stamp = now.isoformat(timespec="seconds")
    was_running = parse_ts(streak.get("zero_since")) is not None
    running_days = streak_days(streak.get("zero_since"), now)
    had = {n for n in ALL_LEGS if parse_ts(streak["legs"].get(n, {}).get("zero_since")) is not None}
    previous = parse_ts(streak.get("last_full_run"))
    gap = previous is not None and (now - previous) > dt.timedelta(hours=max_gap_hours)
    if gap:  # nobody watched for longer than the tolerance: a clean run now proves nothing about the hours between
        for ent in streak["legs"].values():
            if isinstance(ent, dict):
                ent["zero_since"] = None
        running_days = streak_days(streak.get("zero_since"), previous)  # the length that was actually observed
    for name in ALL_LEGS:
        ent = streak["legs"].setdefault(name, {"zero_since": None, "last_ok": None})
        leg = report["legs"][name]
        if leg["status"] == "ok":
            ent["last_ok"] = stamp
            ent["zero_since"] = None if not leg_clean(leg) else (ent["zero_since"] if parse_ts(ent.get("zero_since")) else stamp)
            continue
        last_ok = parse_ts(ent.get("last_ok"))
        if last_ok is None or (now - last_ok) > dt.timedelta(hours=max_gap_hours):
            ent["zero_since"] = None
    starts = [parse_ts(streak["legs"][n].get("zero_since")) for n in ALL_LEGS]
    streak["zero_since"] = max(starts).isoformat(timespec="seconds") if all(starts) else None
    streak["last_full_run"] = stamp
    if was_running and (gap or streak["zero_since"] is None):
        streak["resets"] = safe_int(streak.get("resets")) + 1
        streak["last_reset_at"] = stamp
        streak["last_reset_streak_days"] = round(running_days, 2)
        streak["last_reset_legs"] = (["gap"] if gap else
                                     [n for n in ALL_LEGS
                                      if n in had and parse_ts(streak["legs"][n].get("zero_since")) is None])
    return streak


def apply_reset_alert(streak: dict, report: dict) -> dict:
    """ONE ntfy per reset (resets > reset_alerted); a failed or silent ntfy retries next run."""
    resets, alerted = safe_int(streak.get("resets")), safe_int(streak.get("reset_alerted"))
    result = {"pending": resets > alerted, "sent": False}
    if resets <= alerted:
        return result
    legs = streak.get("last_reset_legs") or []
    examples = []
    for name in legs:
        examples += report["legs"].get(name, {}).get("all_miss_ids", [])[:2]
    days = streak.get("last_reset_streak_days")
    after = f"after {days} clean days" if days is not None else "(its length is unknown)"
    msg = (f"The artifact parity zero streak was reset {after} (at {streak.get('last_reset_at')}).\n"
           f"Legs that broke it: {', '.join(legs) or 'unknown'}"
           + (" (a leg-less reset: the state file was unreadable, or no full run happened within the allowed gap)."
              if legs in (["gap"], ["state-unreadable"]) else "."))
    if examples:
        msg += "\ne.g. " + "; ".join(examples[:5])
    msg += "\nFull list: ~/.local/state/artifact-parity/last-report.json"
    if send_ntfy("artifact-parity: zero streak reset", msg):
        streak["reset_alerted"] = resets
        result["sent"] = True
    return result


# ----------------------------------------------------------------------------- alerting

def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"alerted": {}, "last_alert_at": None, "last_counts": {}}


def plan_alert(report: dict, state: dict, now: dt.datetime, min_interval_h: float) -> dict | None:
    """Return {message, new, title} when a leg that is not clean needs an alert, else None.

    A leg triggers on NEW miss ids, or when it has turned not clean and that episode was never alerted
    (episode_alerted, reset whenever the leg is clean or tolerated): a hook leg pushed over its budget only by a
    smaller denominator has no new ids but still alerts. A tolerated leg never triggers. The rate limit is skipped
    only for a jump: a triggering leg that had zero misses at the last run, or was tolerated and whose new misses
    alone exceed its whole budget (systemic loss). A tolerated leg hovering over its budget line respects the
    limit, and an episode held back stays pending until the limit has passed."""
    new_by_leg = {}
    episodes = state.get("episode_alerted", {})
    for name, leg in report["legs"].items():
        if leg["status"] != "ok" or leg_clean(leg):
            continue
        seen = set(state.get("alerted", {}).get(name, []))
        fresh = [i for i in leg.get("all_miss_ids", []) if i not in seen]
        episode_alerted = episodes.get(name, bool(seen))  # a state file from before episodes: alerted ids = alerted
        if fresh or not episode_alerted:
            new_by_leg[name] = fresh
    if not new_by_leg:
        return None

    def jumps(name: str) -> bool:
        if state.get("last_counts", {}).get(name, 0) == 0:
            return True
        allowed = (report["legs"][name].get("detail") or {}).get("allowed")
        return (bool(state.get("last_tolerated", {}).get(name)) and allowed is not None
                and len(new_by_leg[name]) > allowed)

    last = parse_ts(state.get("last_alert_at"))
    if last and (now - last).total_seconds() < min_interval_h * 3600 and not any(jumps(n) for n in new_by_leg):
        return None
    lines = []
    for name, leg in report["legs"].items():
        if leg["status"] != "ok":
            lines.append(f"{name}: UNREADABLE ({leg.get('error', '')[:80]})")
        elif leg["missing"] and not leg_clean(leg):
            budget = (f", over budget (allowed {leg['detail'].get('allowed')}, "
                      f"over: {json.dumps(leg['detail'].get('over_budget_by_cli', {}), sort_keys=True)})"
                      if "tolerated" in leg else "")
            lines.append(f"{name}: {leg['missing']} missing ({len(new_by_leg.get(name, []))} new){budget}, "
                         f"oldest {fmt_age(leg['oldest_missing_age_seconds'])}")
    examples = []
    for name, fresh in new_by_leg.items():
        by_id = {m["id"]: m for m in report["legs"][name]["misses"]}
        examples += [i for i in (fresh or report["legs"][name].get("all_miss_ids", [])) if i in by_id][:2]
    msg = "Artifact parity: new misses.\n" + "\n".join(lines)
    if examples:
        msg += "\ne.g. " + "; ".join(examples[:5])
    msg += "\nFull list: ~/.local/state/artifact-parity/last-report.json"
    return {"title": "artifact-parity: new misses", "message": msg, "new": new_by_leg}


def send_ntfy(title: str, message: str) -> bool:
    cmd = shlex.split(os.environ.get("ARTIFACT_PARITY_NTFY_CMD", "")) or [str(NTFY_ALERT)]
    try:
        proc = subprocess.run([*cmd, "--title", title, "--priority", "default", "--tags", "artifact,parity",
                               "--", message], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"artifact-parity: ntfy failed: {exc}", file=sys.stderr)
        return False
    if proc.returncode != 0:
        print(f"artifact-parity: ntfy exit {proc.returncode}: {proc.stderr.strip()[:200]}", file=sys.stderr)
        return False
    if "not sending" in (proc.stderr or ""):
        # ntfy-alert exits 0 when it has no token ("Silent no-op ... never breaks a caller"); that is a
        # dropped alert, not a delivered one, so the misses must stay un-alerted and retry next run.
        print(f"artifact-parity: ntfy did not send: {proc.stderr.strip()[:200]}", file=sys.stderr)
        return False
    return True


def apply_alert(report: dict, a, now: dt.datetime) -> dict:
    state_path = a.state_dir / "state.json"
    state = load_state(state_path)
    plan = plan_alert(report, state, now, a.alert_min_interval_hours)
    result = {"sent": False, "new": {k: len(v) for k, v in (plan or {}).get("new", {}).items()}}
    if plan and send_ntfy(plan["title"], plan["message"]):
        result["sent"] = True
        for name, fresh in plan["new"].items():
            state.setdefault("alerted", {})[name] = sorted(set(state.get("alerted", {}).get(name, [])) | set(fresh))
            state.setdefault("episode_alerted", {})[name] = True
        state["last_alert_at"] = now.isoformat(timespec="seconds")
    # Forget ids that were fixed, so a regression of the same item alerts again.
    for name, leg in report["legs"].items():
        if leg["status"] == "ok":
            live = set(leg.get("all_miss_ids", []))
            state.setdefault("alerted", {})[name] = sorted(set(state["alerted"].get(name, [])) & live)
            state.setdefault("last_counts", {})[name] = leg["missing"]  # raw, tolerated or not
            state.setdefault("last_tolerated", {})[name] = bool(leg.get("tolerated"))
            if leg_clean(leg):  # the next time it is not clean is a new episode
                state.setdefault("episode_alerted", {})[name] = False
    atomic_write(state_path, json.dumps(state, indent=1), 0o600)
    return result


# ----------------------------------------------------------------------------- output

def human(report: dict) -> str:
    lines = [f"artifact parity @ {report['generated_at']} (grace {report['grace_minutes']}m, "
             f"window {report['window_days']}d): {'OK' if report['ok'] else 'MISSES'}"]
    if report.get("streak"):
        st = report["streak"]
        lines.append(f"  zero streak {st['days']}d (resets {st['resets']}; legs "
                     + ", ".join(f"{n} {d}d" for n, d in st["legs"].items()) + ")")
    for name, leg in report["legs"].items():
        if leg["status"] != "ok":
            lines.append(f"  {name:<10} ERROR  {leg.get('error')}")
            continue
        lines.append(f"  {name:<10} missing {leg['missing']:>5} / expected {leg['expected']:<6} "
                     f"pending {leg['pending_in_grace']:<4} oldest {fmt_age(leg['oldest_missing_age_seconds'])}"
                     + (f" (tolerated, budget {leg['detail'].get('allowed')})" if leg.get("tolerated") else ""))
        if leg["detail"]:
            lines.append(f"             {json.dumps(leg['detail'], sort_keys=True)}")
        for m in leg["misses"][:3]:
            lines.append(f"             - {m['id']} ({fmt_age(m.get('age_s'))})")
        if leg["missing"] > 3:
            lines.append(f"             ... {leg['missing'] - 3} more (see --json / last-report.json)")
    return "\n".join(lines)


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--json", action="store_true", help="print the full JSON report")
    ap.add_argument("--legs", default=",".join(ALL_LEGS), help="comma list of legs to run")
    ap.add_argument("--window-days", type=int, default=30)
    ap.add_argument("--grace-minutes", type=float, default=15)
    ap.add_argument("--hook-hours", type=float, default=24)
    ap.add_argument("--republish-slack-minutes", type=float, default=30,
                    help="objects newer than the artifact's last ledger update by more than this count as a write after the ledger")
    ap.add_argument("--cutover-file", type=Path, default=CUTOVER_FILE,
                    help="the 5.5 lock record (field cutover_utc) the published audit measures from")
    ap.add_argument("--streak-max-gap-hours", type=float, default=6,
                    help="a leg unreadable longer than this loses its zero streak")
    ap.add_argument("--hook-unpaired-budget", type=float, default=0.002,
                    help="hook leg: unpaired (not provably abandoned) write calls tolerated per CLI as a rate of that "
                         "CLI's write requests, allowed = floor(rate * requested_by_cli); 0 = strict")
    ap.add_argument("--max-list", type=int, default=200, help="missing keys listed per leg; 0 = all")
    ap.add_argument("--alert", action="store_true", help="ntfy one summary on NEW misses")
    ap.add_argument("--alert-min-interval-hours", type=float, default=12)
    ap.add_argument("--soft-exit", action="store_true", help="exit 0 on misses (errors still exit 2)")
    ap.add_argument("--metrics-file", type=Path, default=METRICS_FILE)
    ap.add_argument("--no-metrics", action="store_true")
    ap.add_argument("--state-dir", dest="state_dir", type=Path, default=STATE_DIR)
    ap.add_argument("--no-state", action="store_true", help="do not write last-report.json / dedupe state")
    ap.add_argument("--sidecar-db", type=Path, default=SIDECAR_DB)
    ap.add_argument("--vault-db", type=Path, default=VAULT_DB)
    ap.add_argument("--service-db", type=Path, default=SERVICE_DB,
                    help="artifact-service sqlite (opened read only) for the command leg")
    ap.add_argument("--acknowledged", type=Path, default=ACKNOWLEDGED,
                    help="JSON file of non-final command ledger rows that are known and unresolvable "
                         "(default: ops/live/parity-acknowledged.json)")
    ap.add_argument("--command-spool", type=Path, default=default_command_spool(),
                    help="client command spool for the command leg (default: $ARTIFACTS_COMMAND_SPOOL or "
                         "${XDG_STATE_HOME:-~/.local/state}/artifacts/command-spool)")
    a = ap.parse_args(argv)
    a.legs = [x.strip() for x in a.legs.split(",") if x.strip()]
    bad = [x for x in a.legs if x not in LEG_FUNCS]
    if bad:
        ap.error(f"unknown leg(s): {', '.join(bad)}")
    return a


LOCK_FILE = ".run.lock"
EXIT_BUSY = 4


@contextlib.contextmanager
def run_lock(state_dir: Path):
    """Exclusive, non blocking flock for a run that writes state. Two overlapping runs (the hourly Candybar
    and a manual one, or a slow run and the next tick) would race on streak.json, last-report.json and the
    textfile, and the later writer's older view would win. Yields False when another run holds it."""
    import fcntl
    state_dir.mkdir(parents=True, exist_ok=True)
    handle = open(state_dir / LOCK_FILE, "a")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


def main(argv=None, src: Sources | None = None) -> int:
    a = parse_args(argv)
    if a.no_state:  # writes nothing shared: nothing to serialize
        return run(a, src)
    with run_lock(a.state_dir) as got:
        if not got:
            print("artifact-parity: another run holds the state lock; this one did nothing", file=sys.stderr)
            return 0 if a.soft_exit else EXIT_BUSY
        return run(a, src)


def run(a, src: Sources | None = None) -> int:
    now = now_utc()
    report = build_report(src or Sources(), now, a)
    streak_path = a.state_dir / STREAK_FILE
    streak = load_streak(streak_path, now)
    full_run = set(ALL_LEGS) <= set(a.legs)
    if full_run and not a.no_state:
        update_streak(streak, report, now, a.streak_max_gap_hours)
        atomic_write(streak_path, json.dumps(streak, indent=1), 0o600)
    report["streak"] = {"days": round(streak_days(streak["zero_since"], now), 2), "resets": streak["resets"],
                        "legs": {n: round(streak_days(streak["legs"][n]["zero_since"], now), 2) for n in ALL_LEGS},
                        "updated": full_run and not a.no_state}
    if not a.no_state:
        full = json.loads(json.dumps(report))
        for leg in full["legs"].values():
            leg["misses"] = leg.get("all_miss_ids", [])  # uncapped worklist
        atomic_write(a.state_dir / "last-report.json", json.dumps(full, indent=1, default=str), 0o600)
    if not a.no_metrics:
        atomic_write(a.metrics_file, render_metrics(report, now, streak))
    if a.alert and not a.no_state:
        report["alert"] = apply_alert(report, a, now)
        if full_run:  # a partial run never touches streak.json, alert bookkeeping included
            report["alert"]["streak_reset"] = apply_reset_alert(streak, report)
            atomic_write(streak_path, json.dumps(streak, indent=1), 0o600)
    for leg in report["legs"].values():
        leg.pop("all_miss_ids", None)
    print(json.dumps(report, indent=2, default=str) if a.json else human(report))
    if any(l["status"] != "ok" for l in report["legs"].values()):
        return 2
    if not all(leg_clean(l) for l in report["legs"].values()):
        return 0 if a.soft_exit else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
