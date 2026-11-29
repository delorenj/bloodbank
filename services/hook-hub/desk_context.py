"""car-desk-context: what Jarad said to an agent from the car reaches every one of that agent's sessions (HOLOC-80).

In the car, a voice memo goes first to the fast desk (holocene inbox-watcher, converse.py). The desk often answers in
the agent's voice itself (reply, propose, confirm, cancel, end), and a memo it hands over runs in its own one-off
Bloodbank session. Either way, the agent's other sessions (its long-lived Telegram chat above all) never learned what
was said. The desk records every turn it decides as a `bloodbank.audio.memo.routed` fact, which Candystore keeps; this
handler reads those facts on Hermes `pre_llm_call` and returns the exchanges this session has not seen yet as
`{"context": ...}`. Hermes appends that to the turn's user message and keeps it in the message's `api_content`, so each
exchange is injected into a session once and stays in its history.

Who gets it: sessions Jarad talks in (telegram, cli, the Bloodbank turns the desk and the PMs run). Not subagents and
not unattended runs (cron, oneshot): those would get the same block every run and could act on a car request twice.

Cursor: one small JSON file per (profile, Hermes session): `since` (the oldest unsettled exchange's time, else the
newest settled one's) and the memo ids already settled. Each query looks back OVERLAP_S before `since` (facts are
published off the critical path, so one can land with an older time). A session with no cursor inherits its parent's
(a Telegram /new or switch continues the same chat), else starts LOOKBACK_H hours back.

Fails open: any error is a skipped result and the turn goes ahead without the block. Read-only everywhere except its
own cursor directory; it never writes to a Hermes state.db.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

ROUTED = "bloodbank.audio.memo.routed"
TRANSCRIBED = "bloodbank.audio.memo.transcribed"
REPLIED = "bloodbank.audio.memo.replied"

LOOKBACK_H = float(os.environ.get("CAR_DESK_CONTEXT_LOOKBACK_H", "12"))
OVERLAP_S = 600           # facts publish off the critical path: look this far back before the cursor
PENDING_WAIT_S = 2700     # a handed-over memo is waited for this long (the gateway's detached-turn ceiling)
HEARD_CHARS = 300
SAID_CHARS = 350
TOTAL_CHARS = 3500        # Hermes spills one hook result over 10k to disk, and other handlers share that result
HTTP_TIMEOUT_S = 0.4
LOCAL_TZ = ZoneInfo(os.environ.get("CAR_DESK_CONTEXT_TZ", "America/New_York"))
# Hermes session sources (and payload platforms) that never get the block.
SKIP_SOURCES = {"subagent", "kanban", "tool", "cron", "oneshot"}

# Desk decisions, as the agent should read them. Anything else falls back to "the desk (<action>)".
ACTION_TEXT = {
    "reply": "the desk answered as you",
    "end": "the desk answered as you and closed the conversation",
    "cancel": "the desk answered as you (cancel)",
    "tool": "the desk changed a car setting for you and said",
    "propose": "the desk drafted a brief and read it back",
    "confirm": "the desk sent the brief",
}

Fetch = Callable[[dict], list[dict]]


class Unavailable(Exception):
    """A lookup failed (Candystore slow or down): the exchange stays unsettled and is tried again next turn."""


def state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "33god/hook-hub/car-desk"


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http_fetch(base: str) -> Fetch:
    def fetch(params: dict) -> list[dict]:
        url = f"{base}/events?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_S) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (OSError, ValueError, urllib.error.URLError) as e:
            raise Unavailable(str(e)) from e
        events = body.get("events") if isinstance(body, dict) else None
        return [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []
    return fetch


def agent_ids(profile: str) -> set[str]:
    """Agent ids whose memos belong to this Hermes profile. Today every registry row's id is its profile_name; the
    registry is still read so a renamed profile keeps its car history (best effort: no PyYAML, no file, no rows)."""
    ids = {profile}
    try:
        import yaml  # type: ignore
        path = Path(os.environ.get("HERMES_AGENTS_REGISTRY") or Path.home() / ".hermes/agents-registry.yaml")
        agents = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("agents") or {}
        ids |= {k for k, row in agents.items() if isinstance(row, dict) and row.get("profile_name") == profile}
    except Exception:  # noqa: BLE001 - best effort, the profile name alone is the common case
        pass
    return ids


def state_db(profile: str) -> Path:
    """The profile's state.db. Hermes runs hooks with HERMES_HOME set to the profile's own directory
    (~/.hermes/profiles/<p>), which bb-hook and the hub pass through; elsewhere HERMES_HOME is the Hermes root."""
    home = os.environ.get("HERMES_HOME")
    root = Path.home() / ".hermes"
    if home:
        p = Path(home)
        if p.name == profile and (p / "state.db").is_file():
            return p / "state.db"
        root = p.parent.parent if p.parent.name == "profiles" else p
    return root / "state.db" if profile == "default" else root / "profiles" / profile / "state.db"


def session_row(profile: str, session_id: str) -> dict:
    """This Hermes session's (source, chat_id, parent_session_id), read-only; {} when unknown (a session's very first
    turn can run before its row is written)."""
    db = state_db(profile)
    if not db.is_file():
        return {}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.2)
        try:
            row = con.execute("SELECT source, chat_id, parent_session_id FROM sessions WHERE id = ?",
                              (session_id,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return {}
    return {"source": row[0], "chat_id": row[1], "parent_session_id": row[2]} if row else {}


_IDENTITY = re.compile(r'"(session_id|profile)"\s*:\s*"((?:[^"\\]|\\.)*)"')


def identity(raw: dict) -> tuple[str, str, str]:
    """(profile, session_id, platform) of the Hermes turn. A long session's payload carries its whole
    conversation_history and can pass bb-hook's 1 MiB cap; bb-hook then hands over {"raw": <the cut text>}. Hermes
    writes session_id and profile ahead of extra (agent/shell_hooks.py _payload_fields), so they survive the cut; the
    platform (inside extra) may not, and the session's state.db source covers for it."""
    profile, session = raw.get("profile"), raw.get("session_id")
    extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}
    if isinstance(profile, str) and profile and isinstance(session, str) and session:
        return profile, session, str(extra.get("platform") or "")
    text = raw.get("raw")
    if isinstance(text, str):
        head = text.partition('"extra"')[0][:8192]
        found: dict[str, str] = {}
        for key, val in _IDENTITY.findall(head):
            found.setdefault(key, val)
        return found.get("profile", ""), found.get("session_id", ""), ""
    return "", "", ""


def cursor_path(profile: str, session_id: str) -> Path:
    return state_dir() / hashlib.sha256(f"{profile}:{session_id}".encode()).hexdigest()


def load_cursor(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cursor(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)
    # A cursor idle past the lookback window can no longer change anything: drop it.
    cutoff = time.time() - (LOOKBACK_H + 1) * 3600
    try:
        for entry in os.scandir(path.parent):
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                os.unlink(entry.path)
    except OSError:
        pass


def clip(text: Any, limit: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def memo_of(event: dict) -> str:
    return str((event.get("data") or {}).get("memo_id") or event.get("correlationid") or "")


class Facts:
    """The window's routed, transcribed and replied facts, fetched in one query and joined by memo id. A memo whose
    transcribed or replied fact is outside the window is looked up on its own."""

    def __init__(self, events: list[dict], fetch: Fetch) -> None:
        self.fetch = fetch
        self.routed = [e for e in events if e.get("type") == ROUTED]
        self.by_type: dict[str, dict[str, dict | None]] = {TRANSCRIBED: {}, REPLIED: {}}
        for e in events:  # newest first: setdefault keeps the newest
            if e.get("type") in self.by_type:
                self.by_type[e["type"]].setdefault(memo_of(e), e)

    def one(self, kind: str, memo_id: str) -> dict | None:
        known = self.by_type[kind]
        if memo_id not in known:
            found = self.fetch({"type": kind, "correlationid": memo_id, "limit": 1})  # raises Unavailable
            known[memo_id] = found[0] if found else None
        return known[memo_id]

    def heard(self, data: dict, memo_id: str) -> str:
        """The driver's words: routed.heard_text (the watcher sends it since HOLOC-80), else the transcribed fact."""
        heard = data.get("heard_text")
        if isinstance(heard, str) and heard.strip():
            return heard
        text = ((self.one(TRANSCRIBED, memo_id) or {}).get("data") or {}).get("transcript_text")
        return text if isinstance(text, str) else ""

    def reply(self, memo_id: str) -> tuple[str | None, str | None]:
        """(reply_text, Hermes session id) of a memo the desk handed to the agent, once it answered."""
        data = (self.one(REPLIED, memo_id) or {}).get("data") or {}
        return (data.get("reply_text") or None), (data.get("session_id") or None)


def render_line(event: dict, facts: Facts, session_id: str, now: datetime) -> str | None:
    """The exchange as one line; "" when this session already has it; None when it is not ready (a handed-over memo
    still being answered). Raises Unavailable when a lookup fails."""
    data = event.get("data") or {}
    memo_id = memo_of(event)
    when = parse_time(event.get("time")) or parse_time(data.get("occurred_at"))
    action = str(data.get("action") or "")
    if action == "direct":
        reply, answered_in = facts.reply(memo_id)
        if answered_in and answered_in == session_id:
            return ""  # this very session answered it: it already has the exchange
        if reply:
            outcome = f'handed to you; you answered in a separate car session: "{clip(reply, SAID_CHARS)}"'
        elif when and (now - when).total_seconds() < PENDING_WAIT_S:
            return None  # still being answered: wait, so the line carries the answer
        else:
            outcome = "handed to you in a separate car session (no answer was recorded)"
    else:
        lead = ACTION_TEXT.get(action, f"the desk ({action or 'unknown'})")
        if action == "confirm" and data.get("delegate_to"):
            lead = f"{lead} to {data['delegate_to']}"
        if data.get("title") and action in {"propose", "confirm"}:
            lead = f'{lead} "{clip(data["title"], 120)}"'
        say = data.get("say")
        outcome = f'{lead}: "{clip(say, SAID_CHARS)}"' if isinstance(say, str) and say.strip() else lead
    heard = facts.heard(data, memo_id)
    words = f'Jarad: "{clip(heard, HEARD_CHARS)}"' if heard.strip() else "Jarad: (no transcript)"
    stamp = when.astimezone(LOCAL_TZ).strftime("%a %H:%M") if when else "earlier"
    return f"- {stamp} · {words} → {outcome}"


HEADER = (
    "<car-desk-exchanges>\n"
    "Recently, Jarad talked to you from his car. A fast desk model answers car memos in your voice and hands real "
    "work to you; Jarad heard every line below as you, whether or not you ran that turn. Treat it as part of your own "
    "conversation with him: don't recite it back unless he asks, and don't redo work these lines say was handed to "
    "you or sent."
)
FOOTER = "</car-desk-exchanges>"


def build(profile: str, session_id: str, platform: str = "", *, now: datetime | None = None,
          fetch: Fetch | None = None, session: Callable[[str, str], dict] = session_row) -> tuple[str, str]:
    """(reason, context). Context is "" when there is nothing new. Saves the session's cursor whenever it looked at an
    exchange."""
    if not profile or not session_id:
        return "session_identity_missing", ""
    row = session(profile, session_id)
    for kind in (row.get("source"), platform):
        if kind in SKIP_SOURCES:
            return f"{kind}_session", ""
    now = now or datetime.now(timezone.utc)
    fetch = fetch or http_fetch(os.environ.get("CANDYSTORE_URL", "http://127.0.0.1:8683").rstrip("/"))
    path = cursor_path(profile, session_id)
    cursor = load_cursor(path)
    if not cursor and row.get("parent_session_id"):
        cursor = load_cursor(cursor_path(profile, str(row["parent_session_id"])))  # a /new or switch: same chat
    floor = now - timedelta(hours=LOOKBACK_H)
    since = max(parse_time(cursor.get("since")) or floor, floor)
    seen = {str(x) for x in cursor.get("seen") or []}
    try:
        events = fetch({"type": f"{ROUTED},{TRANSCRIBED},{REPLIED}",
                        "from": iso(since - timedelta(seconds=OVERLAP_S)), "limit": 500})
    except Unavailable:
        return "candystore_unreachable", ""
    facts = Facts(events, fetch)
    if not facts.routed:
        return "nothing_new", ""
    ids = agent_ids(profile)
    mine = sorted((e for e in facts.routed
                   if str((e.get("data") or {}).get("target_agent_id") or "") in ids and memo_of(e) not in seen),
                  key=lambda e: str(e.get("time") or ""))
    if not mine:
        return "nothing_new", ""
    # A memo the desk handed over runs in its own session (thread_id = memo_id, stored as chat_id "bloodbank:<id>" or
    # the bare id), and its prompt already carries the earlier turns of that car conversation: never repeat them there.
    own = str(row.get("chat_id") or "").removeprefix("bloodbank:") or None
    own_conv = next((str(e["data"]["conv_id"]) for e in facts.routed
                     if own and memo_of(e) == own and (e.get("data") or {}).get("conv_id") is not None), None)
    lines: list[str] = []
    unsettled: list[datetime] = []
    for e in mine:
        data = e.get("data") or {}
        memo_id = memo_of(e)
        if own and (memo_id == own or (own_conv and str(data.get("conv_id")) == own_conv)):
            seen.add(memo_id)
            continue
        try:
            line = render_line(e, facts, session_id, now)
        except Unavailable:
            line = None
        if line is None:
            unsettled.append(parse_time(e.get("time")) or now)
            continue
        seen.add(memo_id)
        if line:
            lines.append(line)
    # The newest exchanges that fit; older ones are counted, so the agent knows there were more.
    shown: list[str] = []
    budget = TOTAL_CHARS - len(HEADER) - len(FOOTER) - 80
    for line in reversed(lines):
        if len(line) + 1 > budget:
            break
        shown.insert(0, line)
        budget -= len(line) + 1
    dropped = len(lines) - len(shown)
    newest = max((parse_time(e.get("time")) for e in mine), default=None) or since
    if unsettled:
        newest = min(newest, min(unsettled))  # hold the cursor back so the next turns still find them
    keep_after = iso(floor - timedelta(seconds=OVERLAP_S))
    recent = {memo_of(e) for e in facts.routed if str(e.get("time") or "") >= keep_after}
    save_cursor(path, {"since": iso(max(newest, since)), "seen": sorted(seen & recent),
                       "profile": profile, "updated_at": iso(now)})
    if not shown:
        return ("car_desk_pending" if unsettled else "nothing_new"), ""
    note = [f"- ({dropped} earlier car exchange{'s' if dropped != 1 else ''} not shown)"] if dropped else []
    return "car_desk_exchanges_injected", "\n".join([HEADER, *note, *shown, FOOTER])
