"""Per-CLI session state for hook publishers.

Persists the native session id (mapped to a UUID ``correlationid``), the previous event
id (used as ``causationid`` on the next event so the chain is linked),
a turn counter, and per-tool usage counters. Each CLI chooses its own
on-disk path.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import hashlib
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _git(*args: str, cwd: str | None = None) -> str:
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=1.0,
        )
        return out.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def git_branch(cwd: str | None = None) -> str:
    return _git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd) or "unknown"


def git_remote(cwd: str | None = None) -> str:
    return _git("remote", "get-url", "origin", cwd=cwd)


def git_status_word(cwd: str | None = None) -> str:
    return "modified" if _git("status", "--porcelain", cwd=cwd) else "clean"


def git_files_modified(cwd: str | None = None) -> list[str]:
    out = _git("diff", "--name-only", cwd=cwd)
    return [line for line in out.splitlines() if line.strip()]


def git_commits_since(since_iso: str, cwd: str | None = None) -> list[str]:
    out = _git("log", f"--since={since_iso}", "--format=%H", cwd=cwd)
    return [line for line in out.splitlines() if line.strip()]


# Enough to know a turn again when its hook is retried or its reply comes late.
RECENT_TURNS = 32


class SessionState:
    """File-backed per-CLI session state.

    Keys:
        session_id      — native identity, stable for the life of the CLI session
        last_event_id   — id of the previously published event, used as causation_id
        started_at      — ISO timestamp of session start
        working_directory, git_branch
        turn_number     — bumped on each tool-use event
        conversation_turn_number, current_turn_id — prompt/response identity
        turn_replies    — replies the current turn has had
        bound_turns     — by agent process that held the session, its counted turns (krebs-i19-authority/3 §5.4):
                          {count, recent: the last of them as {seq, submitted_at, native_turn_id}}
        tools_used      — name → count
    """

    def __init__(self, path: Path, *, working_directory: str | None = None,
                 native_id: str | None = None, archive_dir: Path | None = None):
        self.path = path
        self.archive_dir = archive_dir
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._cwd = working_directory or os.getcwd()
        self._native_id = native_id
        self._data: dict[str, Any] = self._load()

    def _fresh(self) -> dict[str, Any]:
        sid = self._native_id or str(uuid.uuid4())
        return {
            "session_id": sid,
            "started_at": _now_iso(),
            "working_directory": self._cwd,
            "git_branch": git_branch(self._cwd),
            "turn_number": 0,
            "conversation_turn_number": 0,
            "tools_used": {},
            # The adapter uses the UUID correlation id before the first event.
            "last_event_id": "",
        }

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return self._keep_turns(self._fresh(), self._archived())
        try:
            return json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError):
            return self._fresh()

    def _archived(self) -> dict[str, Any] | None:
        """The state a previous end of this same native session left behind, if any."""
        if not self.archive_dir or not self._native_id:
            return None
        name = hashlib.sha256(self._native_id.encode("utf-8")).hexdigest()
        try:
            value = json.loads((self.archive_dir / f"{name}.json").read_text())
        except (OSError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    @staticmethod
    def _keep_turns(fresh: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
        """Carry turn identity across a restart of the SAME native session.

        Compaction and resume fire SessionStart again without a new session id. Restarting the counter there
        reissued `<session>:turn:1`, so every consumer that pairs a prompt with its reply by turn id saw one turn
        with many prompts, and a reply that finished after a mid-turn compaction landed on the wrong turn."""
        if previous and previous.get("session_id") == fresh["session_id"]:
            for key in ("conversation_turn_number", "current_turn_id", "turn_replies", "bound_turns", "prepared_publication"):
                if key in previous:
                    fresh[key] = previous[key]
        return fresh

    def _save(self) -> bool:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent,
                                             prefix=".session-", delete=False) as out:
                temporary = out.name
                json.dump(self._data, out, indent=2)
            os.replace(temporary, self.path)
            return True
        except OSError:
            return False
        finally:
            if temporary:
                Path(temporary).unlink(missing_ok=True)

    @property
    def session_id(self) -> str:
        return self._data["session_id"]

    @property
    def last_event_id(self) -> str:
        return self._data["last_event_id"]

    @property
    def working_directory(self) -> str:
        return self._data.get("working_directory", self._cwd)

    @property
    def git_branch(self) -> str:
        return self._data.get("git_branch", "unknown")

    @property
    def turn_number(self) -> int:
        return int(self._data.get("turn_number", 0))

    @property
    def conversation_turn_number(self) -> int:
        return int(self._data.get("conversation_turn_number", 0))

    @property
    def current_turn_id(self) -> str:
        return self._data.get("current_turn_id") or f"{self.session_id}:turn:{max(self.conversation_turn_number, 1)}"

    def begin_turn(self, native_turn_id: str | None = None, *, event_id: str | None = None,
                   incarnation: str | None = None, submitted_at: str | None = None) -> str:
        """Persist one prompt/response identity independently of tool counts.

        With `event_id` (the hub's pinned id) the turn is recorded in the replay ledger in the SAME save, so
        a replay of this publication finds it already counted. With the agent's process and the time of the
        submit, the turn is also numbered for that process."""
        self._data["conversation_turn_number"] = self.conversation_turn_number + 1
        self._data["current_turn_id"] = native_turn_id or f"{self.session_id}:turn:{self.conversation_turn_number}"
        self._data["turn_replies"] = 0
        self._note_step(event_id, "turn")
        before = self._data.get("bound_turns")
        if incarnation and submitted_at:
            self._bind_turn(incarnation, submitted_at, native_turn_id, event_id)
        if not self._save():
            # A number nobody remembers would be given out twice.
            self._data["bound_turns"] = before
        return self.current_turn_id

    def _bind_turn(self, incarnation: str, submitted_at: str, native_turn_id: str | None,
                   event_id: str | None) -> None:
        if self.bound_turn(incarnation, submitted_at=submitted_at, native_turn_id=native_turn_id):
            return  # a retry, or Hermes, which calls its hook once per model call: still the same turn
        held = self._data.get("bound_turns") or {}
        mine = held.get(incarnation) or {"count": 0, "recent": []}
        if mine["recent"] and submitted_at < mine["recent"][-1]["submitted_at"]:
            return  # a late replay; numbering it now would put it after turns it came before
        turn = {"seq": mine["count"] + 1, "submitted_at": submitted_at, "native_turn_id": native_turn_id}
        if event_id:
            turn["event_id"] = event_id
        # Every process keeps its count: two can hold one session in turns, and neither may start at 1 again.
        self._data["bound_turns"] = {**held, incarnation: {
            "count": turn["seq"], "recent": [*mine["recent"], turn][-RECENT_TURNS:]}}

    def bound_turn(self, incarnation: str, *, submitted_at: str | None = None,
                   native_turn_id: str | None = None) -> dict[str, Any]:
        """{turn_seq, submitted_at} of one counted turn of this process, or {}: the one with this id from the
        harness, else the one submitted then, else (a reply that names no turn) the last."""
        recent = ((self._data.get("bound_turns") or {}).get(incarnation) or {}).get("recent", [])
        found = [turn for turn in recent if (
            turn["native_turn_id"] == native_turn_id if native_turn_id
            else submitted_at in (None, turn["submitted_at"]))]
        return {"turn_seq": found[-1]["seq"], "submitted_at": found[-1]["submitted_at"]} if found else {}

    def invocation_turn(self, incarnation: str, *, event_id: str | None = None,
                        native_turn_id: str | None = None) -> dict[str, Any]:
        """Find this hook's turn without falling back to another invocation's turn."""
        recent = ((self._data.get("bound_turns") or {}).get(incarnation) or {}).get("recent", [])
        for turn in reversed(recent):
            if ((event_id and turn.get("event_id") == event_id) or
                    (native_turn_id and turn.get("native_turn_id") == native_turn_id)):
                result = {"turn_seq": turn["seq"], "submitted_at": turn["submitted_at"]}
                if turn.get("event_id"):
                    result["event_id"] = turn["event_id"]
                return result
        return {}

    def end_turn(self, native_turn_id: str | None = None, *, event_id: str | None = None) -> bool:
        """Count the reply being published. True when it had no prompt: the current turn already had its reply.

        A CLI wakes itself for a teammate's message or a hook that says "go on", without a prompt event, and then
        replies again. Under the same id one turn looked like many, so a further reply is `<turn>:reply:2` and on.
        Prompts keep counting 1, 2, 3, which readers that number turns by prompt rely on. A session that never
        reported a prompt cannot tell the difference and is left alone."""
        steps = self.replay_steps(event_id)
        if "reply" not in steps:
            replies = int(self._data.get("turn_replies") or 0) + 1
            self._data["turn_replies"] = replies
            self._note_step(event_id, "reply")
            if replies > 1 and native_turn_id is None and self.conversation_turn_number > 0:
                self._data["current_turn_id"] = f"{self.session_id}:turn:{self.conversation_turn_number}:reply:{replies}"
                self._note_step(event_id, "unprompted")
            self._save()
        return "unprompted" in self.replay_steps(event_id) if event_id else (
            native_turn_id is None and self.conversation_turn_number > 0 and self._data["turn_replies"] > 1)

    # Replay ledger (DW-55): which steps of ONE publication (its pinned event id) already ran. A session's hooks
    # are serialized by the hub, so only the latest id matters; a new id starts a new ledger.
    def replay_steps(self, event_id: str | None) -> set[str]:
        ledger = self._data.get("replay_ledger")
        if not event_id or not isinstance(ledger, dict) or ledger.get("event_id") != event_id:
            return set()
        return {s for s in ledger.get("steps", []) if isinstance(s, str)}

    def _note_step(self, event_id: str | None, step: str) -> None:
        if not event_id:
            return
        ledger = self._data.get("replay_ledger")
        if not isinstance(ledger, dict) or ledger.get("event_id") != event_id:
            ledger = {"event_id": event_id, "steps": []}
        if step not in ledger["steps"]:
            ledger["steps"].append(step)
        self._data["replay_ledger"] = ledger

    def mark_step(self, event_id: str | None, step: str) -> None:
        """Record that `step` of the publication `event_id` ran. A no-op without an id."""
        if event_id:
            self._note_step(event_id, step)
            self._save()

    def publication_envelope(self, event_id: str | None) -> dict | None:
        """Return the exact prepared fact for a pinned retry; never re-resolve it."""
        ledger = self._data.get("prepared_publication")
        if event_id and isinstance(ledger, dict) and ledger.get("id") == event_id:
            envelope = ledger.get("envelope")
            return envelope if isinstance(envelope, dict) else None
        return None

    def prepare_publication(self, event_id: str | None, envelope: dict) -> None:
        if event_id:
            self._data["prepared_publication"] = {"id": event_id, "envelope": envelope}
            self._save()

    @property
    def tools_used(self) -> dict[str, int]:
        return dict(self._data.get("tools_used", {}))

    @property
    def started_at(self) -> str:
        return self._data.get("started_at", _now_iso())

    def reset(self, native_id: str | None = None) -> None:
        """Initialize state while preserving an authoritative native id."""
        self._native_id = native_id or self._native_id
        self._data = self._keep_turns(self._fresh(), self._data)
        self._save()

    def record_event(self, event_id: str) -> None:
        """Set last_event_id so the next event's causation_id points here."""
        self._data["last_event_id"] = event_id
        self._save()

    def bump_tool(self, tool_name: str) -> None:
        used = self._data.setdefault("tools_used", {})
        used[tool_name] = int(used.get(tool_name, 0)) + 1
        self._data["turn_number"] = int(self._data.get("turn_number", 0)) + 1
        self._save()

    def archive(self, archive_dir: Path) -> None:
        """Move the session file into archive_dir on session end. Best effort."""
        if not self.path.exists():
            return
        archive_dir.mkdir(parents=True, exist_ok=True)
        try:
            safe_id = hashlib.sha256(self.session_id.encode("utf-8")).hexdigest()
            self.path.rename(archive_dir / f"{safe_id}.json")
        except OSError:
            pass
