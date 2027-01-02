"""ticket-intake: tell Krebs about every counted turn, so a session's work lands on a ticket (BB-103, BB-104, BB-105).

Krebs decides which ticket a session works on and keeps the record (krebs-i19-authority/3 §5.5). This module only
states what the hooks saw: which turn of which agent process it is, who typed the prompt, which project the folder
belongs to, and which session started this one. It never picks a ticket, never writes to a board and never asks a model.

Two handlers:

    ticket-intake       async, after the publisher has counted the turn. Builds the request and sends it. On Hermes'
                        `subagent_start` it reports who started the child instead.
    ticket-intake-line  sync. Hands the agent the one line Krebs answered with, once.

A request is written to a queue before it is sent, so a dead Krebs or a killed handler loses nothing: the next intake of
any session picks up what is left. What a stopping hub cancels before this handler began is not in the queue; that turn
stays unattributed unless its client calls the hook again, as Hermes does. The operation is the turn. Krebs commits a turn once and gives
the first answer again, which is why an uncertain send is looked up first and can then be repeated unchanged.

State, all 0600 under ~/.local/state/33god/hook-hub/ticket-intake/. A session belongs to one of 256 shards, and one
process at a time works through a shard:

    pending/<shard>/     requests without an answer yet, oldest first; dropped after PENDING_H hours
    locks/<shard>        never removed: two processes must not lock two files for one shard
    attempts/<day>/      intake_execution.py's records with Krebs's answers, by the day the turn was submitted, KEEP_DAYS
                         days. A request is dropped long before its day goes, so no operation outlives its record
    sessions/            the last answer per session, without words
    lines/               a line nobody has seen yet; showing it removes it

The queue holds prompts (secrets taken out, nothing at all under `.no-operator-memory`), the answers hold ticket titles.
Neither goes into the hub's receipts, a log or an error.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from intake_execution import Finding, IntakeExecution, Lookup
from publish_spool import publish_event_id

AGENT_HOOKS = Path(__file__).resolve().parents[1] / "agent-hooks"
if str(AGENT_HOOKS) not in sys.path:
    sys.path.insert(0, str(AGENT_HOOKS))

from clients import get_adapter  # noqa: E402
from core.asm import _matches  # noqa: E402
from core.opt_out import opted_out  # noqa: E402
from core.prompt_origin import origin_kind  # noqa: E402
from core.publisher import UNCERTIFIED, session_incarnation  # noqa: E402
from core.secret_scrub import scrub_text  # noqa: E402
from core.session import SessionState  # noqa: E402

TURN_STARTED = "bloodbank.conversation.turn.started"
INTAKE, EDGE = "session-intake", "session-edge"
HARNESSES = {"claude", "codex", "hermes", "opencode"}  # the CLIs Krebs knows that also have a hook adapter
PERSON = {"operator", "wingman"}
DECIDED = {"ok", "refused", "conflict", "bad_request"}  # sending the same request again cannot change these

PROMPT_BYTES = 64 * 1024
BUDGET_S = 40.0       # below the row's timeout, so a slow Krebs ends here and not in a kill
CALL_S = 25.0
PROJECT_S = 5.0
LINE_WAIT_S = 1.5
RETRY_S = 20.0        # a Hermes turn calls its hook once per model call; Plane must not be asked that often
STRAY_S = 30.0        # a request this old is nobody's current work
STRAYS = 5
PENDING_H = 72        # a weekend without Plane
KEEP_DAYS = 5
SESSION_DAYS = 14

# What a program started from an agent's shell inherits from it.
LAUNCHER_IDS = {"CLAUDE_CODE_SESSION_ID": "claude", "HERMES_SESSION_ID": "hermes", "CODEX_THREAD_ID": "codex"}
# One process that serves many sessions: what it was started from says nothing about any of them.
SERVERS = {"claude": {"daemon"}, "hermes": {"gateway", "dashboard", "serve"}, "codex": {"app-server", "mcp-server"},
           "opencode": {"serve", "web"}}
TERMINAL_SERVERS = {"zellij", "tmux", "tmux: server", "screen"}


def outlives_its_shell(process: Process) -> bool:
    """Then everything below it still has the environment of whoever started it once."""
    return process.comm.lower() in TERMINAL_SERVERS or (process.comm == "claude" and "daemon" in process.arguments())


Krebs = Callable[[str, dict, float], dict]


class Uncertain(Exception):
    """Krebs did not decide, or nobody heard it: the request stays queued."""


# --- state ----------------------------------------------------------------------

def state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "33god/hook-hub/ticket-intake"


def key_of(harness: str, native_id: str) -> str:
    return hashlib.sha256(f"{harness}:{native_id}".encode()).hexdigest()


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as out:
        json.dump(value, out)
    os.replace(temporary, path)


def epoch_ms(moment: str) -> int:
    return int(datetime.fromisoformat(moment.replace("Z", "+00:00")).timestamp() * 1000)


def clean(root: Path, now: float) -> None:
    """Once a day, in passing: there is no clock of its own."""
    oldest = datetime.fromtimestamp(now - KEEP_DAYS * 86400, timezone.utc).strftime("%Y-%m-%d")
    for day in (root / "attempts").iterdir():
        if day.name < oldest:
            shutil.rmtree(day, ignore_errors=True)
    for name in ("sessions", "lines"):
        for path in (root / name).glob("*"):
            try:
                if path.stat().st_mtime < now - SESSION_DAYS * 86400:
                    path.unlink()
            except OSError:
                continue


# --- what the hooks saw -----------------------------------------------------------

def krebs_call(verb: str, request: dict, timeout: float) -> dict:
    done = subprocess.run(["krebs", "authority", verb, "--json"], input=json.dumps(request), text=True,
                          capture_output=True, timeout=timeout)
    return json.loads(done.stdout)


def project_call(cwd: str) -> dict:
    done = subprocess.run(["pj", "info", "--json"], cwd=cwd, text=True, capture_output=True, timeout=PROJECT_S)
    return json.loads(done.stdout)


def board_of(cwd: str, ask: Callable[[str], dict] = project_call) -> dict:
    """The folder's board as PJangler's record has it, in the states of §5.5. Reads only: a stale or missing record is
    reported, never repaired here."""
    board: dict[str, Any] = dict.fromkeys(("project_id", "board_uuid", "workspace_slug", "identifier", "detail"))
    try:
        info = ask(cwd)
        if info.get("ok") is not True:
            error = str(info.get("error") or "")
            state = ("no_project" if error.startswith("Not inside a project") else
                     "conflict" if error.startswith("Conflicting project identities") else "unavailable")
            return {**board, "state": state}
        board["project_id"] = info.get("project_id")
        registry = (info.get("registry") or {}).get("status")
        if registry != "indexed":
            state = {"not-indexed": "no_project", "stale": "stale"}.get(registry, "unavailable")
            return {**board, "state": state, "detail": registry}
        provider = (info.get("manifest") or {}).get("ticket_provider") or {}
        kind, board_id, workspace = (provider.get(k) for k in ("type", "board_id", "workspace"))
        board.update(workspace_slug=workspace, identifier=provider.get("identifier"))
        if kind == "trello":
            return {**board, "state": "trello"}
        if kind != "plane" or not board_id or provider.get("state", "linked") != "linked":
            return {**board, "state": "no_board"}
        if workspace != "33god":
            return {**board, "state": "other_workspace"}
        if not board["identifier"]:
            return {**board, "state": "no_board"}
        return {**board, "state": "ok", "board_uuid": board_id}
    except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError):
        return {**board, "state": "unavailable"}


class Process:
    """One process as /proc tells it; empty when it is gone."""

    def __init__(self, pid: int | str, proc: Path = Path("/proc")) -> None:
        self.comm, self.parent, self.start = "", 0, ""
        self.directory = proc / str(pid)
        try:
            text = (self.directory / "stat").read_text(errors="replace")
            self.comm = text[text.index("(") + 1:text.rindex(")")]
            rest = text[text.rindex(")") + 2:].split()
            self.parent, self.start = int(rest[1]), rest[19]
        except (OSError, ValueError, IndexError):
            pass

    def _words(self, name: str) -> list[str]:
        try:
            return (self.directory / name).read_bytes().decode("utf-8", "replace").split("\0")
        except OSError:
            return []

    def arguments(self) -> list[str]:
        return self._words("cmdline")[1:]

    def environment(self) -> dict[str, str]:
        """As the process was started. What it set for itself later is not in here."""
        return dict(word.split("=", 1) for word in self._words("environ") if "=" in word)


def launched_by(harness: str, native_id: str, pid: str, start: str, proc: Path = Path("/proc")
                ) -> tuple[dict | None, str | None]:
    """(the session whose shell started this agent process, the Krebs command that did), each None when unknown."""
    agent = Process(pid, proc)
    if not start or agent.start != start:
        return None, None  # gone, or the number belongs to another process by now
    if SERVERS.get(harness, set()).intersection(agent.arguments()):
        return None, None
    environment = agent.environment()
    command = environment.get("KREBS_COMMAND_ID") or None
    found = {cli: environment[name] for name, cli in LAUNCHER_IDS.items()
             if environment.get(name) and (cli, environment[name]) != (harness, native_id)}
    nearest, above = None, agent.parent
    for _ in range(32):  # nested agents pass their ids on: the closest one started this process
        ancestor = Process(above, proc) if above > 1 else None
        if ancestor and outlives_its_shell(ancestor):
            old = ancestor.environment()
            if not old:
                return None, None
            found = {cli: environment[name] for name, cli in LAUNCHER_IDS.items()
                     if cli in found and old.get(name) != environment[name]}
            command = None if command == old.get("KREBS_COMMAND_ID") else command
            break
        nearest = ancestor and next((cli for cli in found if _matches(ancestor.comm, cli)), None)
        if nearest or not ancestor:
            break
        above = ancestor.parent
    if len(found) == 1:  # detached from its shell, so not below the agent any more
        nearest = next(iter(found))
    parent = nearest and {"harness": nearest, "native_session_id": found[nearest], "source": "process_environment"}
    return parent or None, command


def intake_request(adapter: Any, payload: dict, state: SessionState, turn: dict, incarnation: str, native_id: str,
                   bound: bool, board: Callable[[str], dict] = board_of, proc: Path = Path("/proc")) -> dict:
    data = adapter.shape_data(state, TURN_STARTED, os.environ.get("BB_HOOK_NATIVE", ""), payload, [])
    cwd = str(data.get("working_directory") or os.getcwd())
    text = data.get("prompt_text") or ""
    origin = origin_kind(text, attended=adapter.attended())
    if opted_out(cwd, state.working_directory, payload.get("cwd"), os.getcwd()):
        text = ""
    text = scrub_text(text, set()).encode("utf-8", "replace")[:PROMPT_BYTES].decode("utf-8", "ignore")
    extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
    platform = str(extra.get("platform") or "") if adapter.name == "hermes" else ""
    parent = command = None
    if platform != "subagent":  # a Hermes child lives in its parent's process; subagent_start names its parent
        parent, command = launched_by(adapter.name, native_id, os.environ.get("BB_HOOK_AGENT_PID", ""),
                                      os.environ.get("BB_HOOK_AGENT_START", ""), proc)
    dispatch = {"platform": platform, "sender_id": str(extra.get("sender_id") or ""),
                "profile": str(payload.get("profile") or "")} if platform == "bloodbank" else None
    return {"schema": "krebs.session-intake/1", "harness": adapter.name, "native_session_id": native_id,
            "session_incarnation": incarnation, "turn_seq": turn["turn_seq"], "submitted_at": turn["submitted_at"],
            "event_id": turn["event_id"], "origin_kind": origin, "prompt": text or None,
            # Only a question to somebody needs the folder's board.
            "board": board(cwd) if origin in PERSON and not bound else None,
            "parent": None if adapter.attended() else parent, "dispatch": dispatch, "command_id": command}


# --- the queue ----------------------------------------------------------------------

class Queue:
    def __init__(self, root: Path | None = None, krebs: Krebs = krebs_call, clock: Callable[[], float] = time.time,
                 budget_s: float = BUDGET_S) -> None:
        self.root, self.krebs, self.clock = root or state_dir(), krebs, clock
        self.deadline = time.monotonic() + budget_s

    def session(self, key: str) -> Path:
        return self.root / "sessions" / f"{key}.json"

    def line(self, key: str) -> Path:
        return self.root / "lines" / f"{key}.json"

    def add(self, key: str, verb: str, operation: str, at: str, request: dict) -> None:
        """Once per operation: a repeated hook for the same turn keeps the request that is already there."""
        path = self.path(key, operation, at, request.get("turn_seq", 0))
        if not path.exists():
            write_json(path, {"session": key, "verb": verb, "operation": operation, "at": at, "request": request})

    def path(self, key: str, operation: str, at: str, turn: int = 0) -> Path:
        return self.root / "pending" / key[:2] / f"{epoch_ms(at):015d}-{turn:06d}-{operation}.json"

    @contextmanager
    def _only(self, shard: str) -> Iterator[bool]:
        directory = self.root / "locks"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(directory / shard, "a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            yield True

    def work(self, shard: str) -> dict[str, dict | None]:
        """Send what the shard holds, each session in order. {operation: answer, or None when still undecided}.

        Never waits for the process that has the shard: whoever holds it looks once more after letting go, so a request
        added in the meantime is its job."""
        answers: dict[str, dict | None] = {}
        seen: set[str] = set()
        while time.monotonic() < self.deadline:
            with self._only(shard) as mine:
                if not mine:
                    break
                seen.update(path.name for path in self.waiting(shard))
                answers.update(self._drain(shard))
            if seen.issuperset(path.name for path in self.waiting(shard)):
                break
        return answers

    def waiting(self, shard: str) -> list[Path]:
        return sorted((self.root / "pending" / shard).glob("[0-9]*.json"))

    def _drain(self, shard: str) -> dict[str, dict | None]:
        answers: dict[str, dict | None] = {}
        held: set[str] = set()
        now = self.clock()
        for path in self.waiting(shard):
            record = read_json(path)
            if not record or now - int(path.name[:15]) / 1000 > PENDING_H * 3600:
                path.unlink(missing_ok=True)
                continue
            session = record["session"]
            if session in held:
                continue
            if now - record.get("tried_at", 0) < RETRY_S:
                held.add(session)
                continue
            if self.deadline - time.monotonic() < 1:
                break
            answer = self._send(record)
            answers[record["operation"]] = answer
            if answer is None:
                write_json(path, {**record, "tried_at": self.clock()})
                # Order matters to a session's reader, not to Krebs, which puts a late turn in its place. So one
                # request that keeps failing does not hold up the rest for a day.
                if now - int(path.name[:15]) / 1000 < 600:
                    held.add(session)
                self._no_answer(record)
                continue
            self._answered(record, answer)
            path.unlink(missing_ok=True)
        return answers

    def _send(self, record: dict) -> dict | None:
        verb, request = record["verb"], record["request"]
        deadline = min(self.deadline, time.monotonic() + CALL_S)

        def ask(body: dict) -> dict:
            answer = self.krebs(verb, body, max(0.1, deadline - time.monotonic() - 0.2))
            if not isinstance(answer, dict) or answer.get("outcome") not in DECIDED:
                raise Uncertain
            return answer

        def lookup(_operation: str, _generation: int) -> Lookup:
            if verb == EDGE:
                return Lookup(Finding.RETRY_SAFE)  # a known edge is answered "known"
            first = ask({k: request[k] for k in ("schema", "harness", "native_session_id", "event_id")}
                        | {"lookup": True})
            if first.get("found") is True:
                return Lookup(Finding.COMMITTED, first)
            # Safe although the first send may still be running: Krebs commits an event id once and answers the same.
            return Lookup(Finding.RETRY_SAFE if first.get("found") is False else Finding.UNKNOWN)

        day = self.root / "attempts" / record["at"][:10]
        if not day.is_dir():
            day.mkdir(mode=0o700, parents=True, exist_ok=True)
            clean(self.root, self.clock())
        done = IntakeExecution(day / f"{record['session'][:2]}.sqlite3", day / "locks").run(
            record["operation"], deadline, lambda _operation, _generation: ask(request), lookup)
        return done.value if done.status == "done" else None

    def _answered(self, record: dict, answer: dict) -> None:
        if record["verb"] != INTAKE:
            return
        last = read_json(self.session(record["session"]))
        if last.get("at", "") > record["at"]:
            return  # a late answer; the session has gone on
        line = answer.get("line")
        if isinstance(line, str) and line.strip():
            # Before the answer itself: whoever sees the answer finds the line.
            write_json(self.line(record["session"]), {"operation": record["operation"], "line": line.strip()[:1000]})
        decided = answer["outcome"] == "ok"
        write_json(self.session(record["session"]), {
            "operation": record["operation"], "at": record["at"], "answered": True,
            "action": answer.get("action") if decided else answer["outcome"],
            "bound": bool(answer.get("ticket")) if decided else last.get("bound", False)})

    def _no_answer(self, record: dict) -> None:
        """So that the next prompts do not wait for a Krebs that is down."""
        if record["verb"] == INTAKE and not self.session(record["session"]).exists():
            write_json(self.session(record["session"]),
                       {"operation": record["operation"], "at": record["at"], "answered": False, "bound": False})

    def strays(self, own: str) -> None:
        """Requests whose session may never prompt again: most dispatched sessions have one turn. Each session starts
        at its own shard and passes one that stays undecided, so that one does not stand before all the others."""
        done = undecided = 0
        for directory in sorted((self.root / "pending").glob("[0-9a-f][0-9a-f]"), key=lambda d: (d.name < own, d.name)):
            if done >= STRAYS or self.deadline - time.monotonic() < 10:
                return
            first = next(iter(self.waiting(directory.name)), None)
            if directory.name == own or not first or self.clock() - int(first.name[:15]) / 1000 < STRAY_S:
                continue
            answers = self.work(directory.name)
            undecided += None in answers.values()
            if undecided > 1:
                return  # Krebs is down rather than that one request odd
            done += len(answers)


# --- the handlers ---------------------------------------------------------------------

def outcome(status: str, reason: str, stdout: str = "") -> dict:
    from concerns import result
    return result(status, reason, stdout, 1 if status == "failed" else 0)


def send(queue: Queue, key: str, operation: str) -> dict:
    shard = key[:2]
    answers = queue.work(shard)
    answer = answers.get(operation)
    if None not in answers.values():
        queue.strays(shard)
    if answer is None:
        return outcome("failed", "krebs_undecided") if operation in answers else outcome("skipped", "already_queued")
    if answer["outcome"] == "ok":
        return outcome("succeeded", f"ticket_{answer.get('action')}")
    code = ((answer.get("reasons") or [{}])[0] or {}).get("code") or "request"
    return outcome("failed", f"krebs_{answer['outcome']}_{code}"[:96])


def turn_of(cli: str, payload: dict) -> tuple[Any, str, str, SessionState | None, dict, str]:
    """(adapter, native session, incarnation, its state, this hook's turn, why there is none)."""
    adapter = get_adapter(cli)
    native_id = adapter.native_session_id(payload) or ""
    incarnation = session_incarnation(cli)
    path = adapter.get_session_path(payload)
    if not native_id:
        return adapter, "", incarnation, None, {}, "session_identity_missing"
    if incarnation == UNCERTIFIED:
        return adapter, native_id, incarnation, None, {}, "process_not_certified"
    if not path.is_file():
        return adapter, native_id, incarnation, None, {}, "turn_not_counted"
    state = SessionState(path=path, native_id=native_id, archive_dir=adapter.sessions_dir)
    invocation = os.environ.get("BB_HOOK_INVOCATION_ID", "")
    turn = state.invocation_turn(incarnation, event_id=publish_event_id(invocation) if invocation else None,
                                 native_turn_id=adapter.native_turn_id(payload))
    # A turn counted before its event id was kept cannot be named to Krebs.
    return adapter, native_id, incarnation, state, turn, "" if turn.get("event_id") else "turn_not_counted"


def intake(payload: dict, cli: str, queue: Queue | None = None, board: Callable[[str], dict] = board_of,
           proc: Path = Path("/proc")) -> dict:
    """The async row, on a prompt."""
    if cli not in HARNESSES:
        return outcome("skipped", "harness_unknown_to_krebs")
    adapter, native_id, incarnation, state, turn, missing = turn_of(cli, payload)
    if missing or state is None:
        return outcome("skipped", missing)
    queue = queue or Queue()
    key = key_of(cli, native_id)
    last = read_json(queue.session(key))
    if last.get("answered") and last.get("operation") == turn["event_id"]:
        return outcome("skipped", "turn_already_answered")
    if not queue.path(key, turn["event_id"], turn["submitted_at"], turn["turn_seq"]).exists():
        request = intake_request(adapter, payload, state, turn, incarnation, native_id, bool(last.get("bound")),
                                 board, proc)
        queue.add(key, INTAKE, turn["event_id"], turn["submitted_at"], request)
    return send(queue, key, turn["event_id"])


def edge(payload: dict, cli: str, queue: Queue | None = None) -> dict:
    """The async row, on Hermes' subagent_start."""
    extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
    parent, child = payload.get("session_id"), extra.get("child_session_id")
    if not (isinstance(parent, str) and parent and isinstance(child, str) and child and parent != child):
        return outcome("skipped", "session_identity_missing")
    queue = queue or Queue()
    operation = publish_event_id(f"edge:{cli}:{parent}:{child}")
    at = datetime.fromtimestamp(queue.clock(), timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    queue.add(key_of(cli, child), EDGE, operation, at, {
        "schema": "krebs.session-edge/1", "child": {"harness": cli, "native_session_id": child},
        "parent": {"harness": cli, "native_session_id": parent}, "observed_at": at, "source": "subagent_start",
        "ref": str(extra.get("child_subagent_id") or child)})
    return send(queue, key_of(cli, child), operation)


def line(payload: dict, cli: str, native: str, root: Path | None = None, wait_s: float = LINE_WAIT_S) -> dict:
    """The sync row. Waits only for a session's very first answer, and only when somebody is there to ask."""
    from concerns import context_output
    adapter = get_adapter(cli)
    native_id = adapter.native_session_id(payload) or ""
    if not adapter.attended():
        return outcome("skipped", "nobody_at_the_session")
    if not native_id or session_incarnation(cli) == UNCERTIFIED:
        return outcome("skipped", "process_not_certified")
    queue = Queue(root, budget_s=0)
    key = key_of(cli, native_id)
    until = time.monotonic() + wait_s
    while not queue.session(key).exists() and time.monotonic() < until:
        time.sleep(0.05)
    mine = queue.line(key).with_suffix(f".{os.getpid()}")
    try:
        os.rename(queue.line(key), mine)  # two prompts at once cannot both show it
    except OSError:
        return outcome("skipped", "nothing_to_say" if queue.session(key).exists() else "no_answer_yet")
    text = read_json(mine).get("line")
    mine.unlink(missing_ok=True)
    if not isinstance(text, str) or not text:
        return outcome("skipped", "nothing_to_say")
    return outcome("succeeded", "ticket_line_shown", context_output(text, cli, native))


def handle(concern: str, payload: dict, cli: str, native: str) -> dict:
    os.umask(0o077)
    if os.environ.get("TICKET_INTAKE", "1").lower() in {"0", "off", "false"}:
        return outcome("skipped", "intake_disabled")
    if concern == "ticket-intake-line":
        return line(payload, cli, native)
    return edge(payload, cli) if native == "subagent_start" else intake(payload, cli)
