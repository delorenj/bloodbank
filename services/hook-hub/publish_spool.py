"""Publisher work a stopping hub could not finish, handed to the next hub (DW-55 open item 1).

The receipt journal is payload-free by design, and a publisher cannot run again without its hook's
payload. So the hub keeps in memory what each queued or running bloodbank-publisher needs (the hook
request minus transport fields, its role and its handler row). When the shutdown drain grace ends with
publishers still queued or running, it writes them all to ONE spool file (write, fsync, rename, fsync
the directory) before it cancels anything. The next hub loads every spool file at start, keeps those
receipt rows pending through recover(), re-enqueues each entry once in its original order (the
per-session lock then keeps arrival order) and deletes the files. From then on the work is owned in
memory again, so a second restart spools whatever is still unfinished.

A publisher that was running when the grace ended may already have reached the broker. Its replay
reuses the same envelope id (publish_event_id: uuid5 of the invocation id, handed to the publisher as
BB_HOOK_EVENT_ID), and every layer keys on it: Candystore stores an event id once (ON CONFLICT (id) DO NOTHING),
the wire carries it as Nats-Msg-Id (JetStream drops a duplicate), and the publisher keeps a per-session ledger
of the steps that id already applied (turn counted, before/post-publish bookkeeping, published) so a replay of a
publisher that had started neither recounts the turn nor sends the event again (core/session.py replay_steps,
core/publisher.py run). An attention alert carries the pinned id and a marker file records it was sent.
What is left is at-least-once for a core-NATS subscriber when the kill lands between the PUB and the ledger write.

Files are 0600 in a 0700 directory beside the receipt journal: they hold hook payloads, which the
journal never does. Stdlib only.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SPOOL_VERSION = 1
# The request fields a publisher run reads (_child_env, _child_cwd, native_session_id). Nothing else.
REQUEST_FIELDS = ("v", "cli", "native", "payload", "env", "cwd", "invocation_id", "observed_at",
                  "journaled", "parent_pid", "agent_pid", "agent_start", "agent_comm")
EVENT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://33god.dev/hook-hub/publish")


def publish_event_id(invocation_id: str) -> str:
    """The envelope id of one invocation's publication: the same for its first run and every replay."""
    return str(uuid.uuid5(EVENT_NAMESPACE, str(invocation_id)))


def spool_entry(req: dict[str, Any], role: str | None, handler: dict[str, Any], *,
                state: str, replays: int) -> dict[str, Any]:
    """One spooled publication. `state` is queued (never started) or started (killed by the stop)."""
    return {"v": SPOOL_VERSION, "invocation_id": str(req.get("invocation_id", "")), "state": state,
            "replays": int(replays), "role": role, "handler": handler,
            "request": {key: req[key] for key in REQUEST_FIELDS if key in req}}


class PublishSpool:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def write(self, entries: list[dict[str, Any]]) -> Path:
        """Persist `entries` atomically and durably; return the file. Raises OSError."""
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = f"spool-{time.time_ns():020d}-{os.getpid()}.json"
        final, temp = self.directory / name, self.directory / f".{name}.tmp"
        body = json.dumps({"v": SPOOL_VERSION, "pid": os.getpid(),
                           "written_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                           "entries": entries}, separators=(",", ":")).encode()
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(body)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, final)
        directory = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return final

    def load(self) -> tuple[list[dict[str, Any]], list[Path], list[str]]:
        """(entries in spool order, the first per invocation; files read; names quarantined).

        A file that does not parse is renamed `<name>.corrupt` and reported, never silently retried or
        deleted. Loading changes nothing else: discard() runs once the entries are re-enqueued.
        """
        if not self.directory.is_dir():
            return [], [], []
        entries: list[dict[str, Any]] = []
        files: list[Path] = []
        bad: list[str] = []
        seen: set[str] = set()
        for path in sorted(self.directory.glob("spool-*.json")):
            try:
                rows = json.loads(path.read_bytes())["entries"]
                if not isinstance(rows, list):
                    raise TypeError("entries is not a list")
            except (OSError, ValueError, KeyError, TypeError):
                try:
                    path.rename(path.with_name(path.name + ".corrupt"))
                except OSError:
                    pass
                bad.append(path.name)
                continue
            files.append(path)
            for row in rows:
                if not (isinstance(row, dict) and isinstance(row.get("invocation_id"), str) and row["invocation_id"]
                        and isinstance(row.get("request"), dict) and isinstance(row.get("handler"), dict)):
                    continue
                if row["invocation_id"] in seen:
                    continue
                seen.add(row["invocation_id"])
                entries.append(row)
        return entries, files, bad

    def discard(self, files: list[Path]) -> None:
        for path in files:
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def pending_files(self) -> int:
        try:
            return sum(1 for _ in self.directory.glob("spool-*.json"))
        except OSError:
            return 0
