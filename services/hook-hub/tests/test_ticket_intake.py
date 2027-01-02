"""The hub's half of krebs-i19-authority/3 §5.5: what it tells Krebs about a turn, and how it survives a lost answer.

Krebs, PJangler and /proc are stand-ins. The state directory is the test's own, and a test that forgets a stand-in hits
`no_real_calls` instead of the live authority.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HUB), str(HUB.parent / "agent-hooks")]

import concerns  # noqa: E402
import hub  # noqa: E402
import ticket_intake as ti  # noqa: E402
from clients import get_adapter  # noqa: E402
from core.session import SessionState  # noqa: E402
from publish_spool import publish_event_id  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=2)
PROCESS = ("41", "900")
OK_BOARD = {"state": "ok", "project_id": "p", "board_uuid": "b-uuid", "workspace_slug": "33god", "identifier": "BB",
            "detail": None}


def at(seconds: float) -> str:
    return (NOW + timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Krebs:
    """Commits an operation once and repeats the first answer, as the real one does."""

    def __init__(self, **answer) -> None:
        self.answer = {"outcome": "ok", "action": "bound", "ticket": {"ref": "BB-1", "title": "secret title"},
                       "line": "Ticket BB-1", **answer}
        self.calls: list[tuple[str, dict]] = []
        self.kept: dict[str, dict] = {}
        self.down = False            # nothing arrives
        self.lose_answers = False    # it arrives and is committed; nobody hears the answer
        self.undecided: set[str] = set()

    def __call__(self, verb: str, request: dict, _timeout: float) -> dict:
        self.calls.append((verb, request))
        if self.down:
            raise subprocess.TimeoutExpired("krebs", 1)
        operation = request.get("event_id") or json.dumps(request["child"])
        if request.get("lookup"):
            kept = self.kept.get(operation)
            return {"outcome": "ok", "found": bool(kept), **(kept or {})}
        if operation in self.undecided:
            return {"outcome": "unknown", "reasons": [{"code": "undecided", "text": "Plane is down"}]}
        answer = self.kept.setdefault(operation, self.answer)
        if self.lose_answers:
            raise OSError("broken pipe")
        return answer

    def sent(self, *, lookups: bool = False) -> list[dict]:
        return [r for _, r in self.calls if bool(r.get("lookup")) == lookups]


class Machine:
    """One hub, several sessions: counts a turn as the publisher does, then runs the handler for it."""

    def __init__(self, monkeypatch, tmp_path: Path) -> None:
        self.mp, self.home, self.krebs, self.now = monkeypatch, tmp_path, Krebs(), NOW.timestamp() + 120
        self.root, self.proc, self.work = tmp_path / "intake", tmp_path / "proc", tmp_path / "work"
        self.boards: list[str] = []
        self.board_answer = OK_BOARD
        self.work.mkdir()
        self.clock = lambda: self.now
        monkeypatch.chdir(self.work)

    def queue(self, **kw) -> ti.Queue:
        return ti.Queue(self.root, self.krebs, self.clock, **kw)

    def board(self, cwd: str) -> dict:
        self.boards.append(cwd)
        return self.board_answer

    def environment(self, cli: str, invocation: str, process=PROCESS, attended: bool = True) -> None:
        self.mp.setenv("BB_HOOK_INVOCATION_ID", invocation)
        for name, value in zip(("PID", "START", "COMM"), (*process, cli)):
            self.mp.setenv(f"BB_HOOK_AGENT_{name}", value)
        self.mp.setenv("CLAUDE_CODE_SESSION_ATTENDED", "1" if attended else "0")

    def payload(self, cli: str, sid: str, prompt: str, native_turn: str | None, extra: dict) -> dict:
        if cli == "hermes":
            return {"session_id": sid, "cwd": str(self.work), "profile": "bloodbank-pm",
                    "extra": {"user_message": prompt, "turn_id": native_turn, **extra}}
        return {"session_id": sid, "cwd": str(self.work), "prompt": prompt, **extra}

    def prompt(self, text: str = "do it", *, sid: str = "s", cli: str = "claude", when: float = 0, invocation: str = "",
               native_turn: str | None = None, process=PROCESS, attended: bool = True, queue: ti.Queue | None = None,
               **extra) -> dict:
        invocation = invocation or f"{sid}:{when}"
        self.environment(cli, invocation, process, attended)
        payload = self.payload(cli, sid, text, native_turn, extra)
        adapter = get_adapter(cli)
        SessionState(path=adapter.get_session_path(payload), native_id=sid).begin_turn(
            native_turn, event_id=publish_event_id(invocation), submitted_at=at(when),
            incarnation=":".join(process))
        return ti.intake(payload, cli, queue or self.queue(), self.board, self.proc)["_hook_hub"]

    def line(self, *, sid: str = "s", attended: bool = True, wait_s: float = 0) -> dict:
        self.environment("claude", "line", attended=attended)
        return ti.line({"session_id": sid, "prompt": "x"}, "claude", "UserPromptSubmit", self.root, wait_s)

    def process(self, pid: int, comm: str, *, parent: int = 1, start: int = 900, args=(), **environment) -> None:
        directory = self.proc / str(pid)
        directory.mkdir(parents=True)
        fields = ["S", str(parent), *["0"] * 17, str(start), "0"]
        (directory / "stat").write_text(f"{pid} ({comm}) {' '.join(fields)}")
        (directory / "cmdline").write_bytes("\0".join([comm, *args, ""]).encode())
        (directory / "environ").write_bytes("\0".join([*(f"{k}={v}" for k, v in environment.items()), ""]).encode())

    def pending(self) -> list[dict]:
        return [ti.read_json(p) for p in sorted(self.root.glob("pending/*/*.json"), key=lambda p: p.name)]


@pytest.fixture(autouse=True)
def no_real_calls(monkeypatch, tmp_path):
    def refuse(command, *_a, **_kw):
        if command[0] == "git":
            return subprocess.CompletedProcess(command, 1, "", "")
        raise AssertionError(f"a test reached {command[0]}")
    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for name in (*ti.LAUNCHER_IDS, "KREBS_COMMAND_ID", "TICKET_INTAKE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def machine(monkeypatch, tmp_path) -> Machine:
    return Machine(monkeypatch, tmp_path)


# --- the request ---------------------------------------------------------------------

def test_an_operators_prompt_is_told_with_its_turn_and_board(machine):
    assert machine.prompt("work on BB-1") == {"status": "succeeded", "reason": "ticket_bound", "exit_code": 0}
    assert machine.krebs.calls == [("session-intake", {
        "schema": "krebs.session-intake/1", "harness": "claude", "native_session_id": "s",
        "session_incarnation": "41:900", "turn_seq": 1, "submitted_at": at(0), "event_id": publish_event_id("s:0"),
        "origin_kind": "operator", "prompt": "work on BB-1", "board": OK_BOARD, "parent": None, "dispatch": None,
        "command_id": None})]
    assert machine.pending() == []


def test_two_sessions_in_one_folder_stay_apart(machine):
    machine.prompt("one", sid="a", when=0)
    machine.krebs.answer = {**machine.krebs.answer, "ticket": None, "action": "none", "line": "Other"}
    machine.prompt("two", sid="b", when=1)
    first, second = machine.krebs.sent()
    assert (first["native_session_id"], first["turn_seq"]) == ("a", 1)
    assert (second["native_session_id"], second["turn_seq"]) == ("b", 1)
    assert "Ticket BB-1" in machine.line(sid="a")["stdout"]
    assert "Other" in machine.line(sid="b")["stdout"]


def test_the_board_is_looked_up_only_to_ask_somebody(machine):
    machine.prompt("[crank] go on", when=0)
    machine.prompt("<task-notification> done", when=1)
    machine.prompt("unattended", when=2, attended=False)
    assert machine.boards == []
    machine.krebs.answer = {**machine.krebs.answer, "action": "ask", "ticket": None}
    machine.prompt("a question", sid="t", when=3)
    machine.prompt("still no ticket", sid="t", when=4)
    assert len(machine.boards) == 2
    machine.krebs.answer = {**machine.krebs.answer, "action": "bound", "ticket": {"ref": "BB-1"}}
    machine.prompt("now it has one", sid="t", when=5)
    machine.prompt("bound by now", sid="t", when=6)
    assert len(machine.boards) == 3
    assert machine.krebs.sent()[-1]["board"] is None


def test_a_crank_tag_after_the_operators_own_words_is_still_cranks(machine):
    machine.prompt("my draft [crank relay] send it")
    assert machine.krebs.sent()[0]["origin_kind"] == "crank_relay"


def test_client_work_keeps_its_words(machine):
    (machine.home / ".no-operator-memory").write_text("")
    machine.prompt("confidential BB-1")
    request = machine.krebs.sent()[0]
    assert (request["prompt"], request["origin_kind"]) == (None, "operator")


def test_a_long_prompt_is_cut_and_a_secret_taken_out(machine):
    key = "sk-" + "a1" * 12
    machine.prompt(f"use {key} " + "é" * ti.PROMPT_BYTES)
    prompt = machine.krebs.sent()[0]["prompt"]
    assert key not in prompt and prompt.startswith("use [redacted:api_key] ")
    assert ti.PROMPT_BYTES - 1 <= len(prompt.encode()) <= ti.PROMPT_BYTES


@pytest.mark.parametrize("info, state", [
    ({"ok": False, "error": "Not inside a project: no .project.json found"}, "no_project"),
    ({"ok": False, "error": "Conflicting project identities in /x"}, "conflict"),
    ({"ok": False, "error": "Cannot read project manifest /x"}, "unavailable"),
    ({"registry": {"status": "not-indexed"}}, "no_project"),
    ({"registry": {"status": "stale"}}, "stale"),
    ({"registry": {"status": "unavailable"}}, "unavailable"),
    ({"registry": None}, "unavailable"),
    ({"manifest": {}}, "no_board"),
    ({"manifest": {"ticket_provider": {"type": "trello", "board_id": "t"}}}, "trello"),
    ({"manifest": {"ticket_provider": {"type": "plane", "board_id": None, "workspace": "33god"}}}, "no_board"),
    ({"manifest": {"ticket_provider": {"type": "plane", "board_id": "b", "workspace": "33god", "identifier": "BB",
                                       "state": "pending"}}}, "no_board"),
    ({"manifest": {"ticket_provider": {"type": "plane", "board_id": "b", "workspace": "automaticai",
                                       "identifier": "AAI"}}}, "other_workspace"),
    ({}, "ok"),
    ([], "unavailable"),
])
def test_each_board_state(info, state):
    good = {"ok": True, "project_id": "p", "registry": {"status": "indexed"}, "manifest": {"ticket_provider": {
        "type": "plane", "board_id": "b", "workspace": "33god", "identifier": "BB", "state": "linked"}}}
    board = ti.board_of("/x", lambda _cwd: {**good, **info} if isinstance(info, dict) else info)
    assert board["state"] == state
    assert set(board) == set(OK_BOARD)
    if state == "ok":
        assert (board["board_uuid"], board["workspace_slug"], board["identifier"]) == ("b", "33god", "BB")


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("pj", 5), FileNotFoundError("pj"), ValueError("no json")])
def test_a_project_that_cannot_be_read_is_unavailable(error):
    def ask(_cwd):
        raise error
    assert ti.board_of("/x", ask)["state"] == "unavailable"


# --- who started it ------------------------------------------------------------------

def test_an_unattended_session_names_the_one_that_started_it(machine):
    machine.process(41, "claude", HERMES_SESSION_ID="h1", KREBS_COMMAND_ID="cmd")
    machine.prompt("go", attended=False)
    request = machine.krebs.sent()[0]
    assert request["parent"] == {"harness": "hermes", "native_session_id": "h1", "source": "process_environment"}
    assert request["command_id"] == "cmd"


def test_somebody_at_the_session_started_it_themselves(machine):
    machine.process(41, "claude", HERMES_SESSION_ID="h1")
    machine.prompt("go")
    assert machine.krebs.sent()[0]["parent"] is None


@pytest.mark.parametrize("comm, environment, args, start", [
    ("claude", {"CLAUDE_CODE_SESSION_ID": "s"}, (), 900),                       # its own id
    ("claude", {"HERMES_SESSION_ID": "h1"}, (), 901),                           # another process has the number now
    ("claude", {}, (), 900),
])
def test_no_parent_is_invented(machine, comm, environment, args, start):
    machine.process(41, comm, args=args, start=start, **environment)
    machine.prompt("go", attended=False)
    assert machine.krebs.sent()[0]["parent"] is None


@pytest.mark.parametrize("cli, args", [("hermes", ("-I", "-c", "code", "gateway", "run")),
                                       ("codex", ("-c", "x=true", "app-server", "--listen")),
                                       ("opencode", ("serve", "--service"))])
def test_a_process_that_serves_many_sessions_says_nothing_about_one(machine, cli, args):
    machine.process(41, cli, args=args, CLAUDE_CODE_SESSION_ID="c1", KREBS_COMMAND_ID="cmd")
    assert ti.launched_by(cli, "s", *PROCESS, machine.proc) == (None, None)


def test_of_nested_agents_the_closest_is_the_parent(machine):
    both = {"HERMES_SESSION_ID": "h1", "CLAUDE_CODE_SESSION_ID": "c1"}
    machine.process(41, "codex", parent=40, **both)
    machine.process(40, "zsh", parent=39)
    machine.process(39, "claude", parent=38)
    machine.process(38, "hermes")
    assert ti.launched_by("codex", "s", *PROCESS, machine.proc)[0]["native_session_id"] == "c1"


def test_nested_ids_without_a_living_ancestor_are_ambiguous(machine):
    machine.process(41, "codex", HERMES_SESSION_ID="h1", CLAUDE_CODE_SESSION_ID="c1")
    assert ti.launched_by("codex", "s", *PROCESS, machine.proc)[0] is None


def test_a_detached_agent_with_one_id_still_names_its_parent(machine):
    machine.process(41, "codex", HERMES_SESSION_ID="h1", KREBS_COMMAND_ID="cmd")
    assert ti.launched_by("codex", "s", *PROCESS, machine.proc) == (
        {"harness": "hermes", "native_session_id": "h1", "source": "process_environment"}, "cmd")


@pytest.mark.parametrize("comm, args", [("zellij", ("--server", "/run/x")), ("tmux: server", ()),
                                        ("claude", ("daemon", "run"))])
def test_what_a_long_lived_server_was_started_from_is_nobodys_parent(machine, comm, args):
    """Every pane inherits the environment of whoever started the terminal server, perhaps weeks ago."""
    old = {"CLAUDE_CODE_SESSION_ID": "old", "KREBS_COMMAND_ID": "old"}
    machine.process(41, "codex", parent=40, **old)
    machine.process(40, "zsh", parent=39, **old)
    machine.process(39, comm, args=args, parent=38, **old)
    machine.process(38, "claude")
    assert ti.launched_by("codex", "s", *PROCESS, machine.proc) == (None, None)


def test_what_was_set_below_a_terminal_server_counts(machine):
    """`krebs tick` run by hand in a pane: the command id is its own, the session id is the server's."""
    machine.process(41, "hermes", parent=40, CLAUDE_CODE_SESSION_ID="old", KREBS_COMMAND_ID="new")
    machine.process(40, "zellij", CLAUDE_CODE_SESSION_ID="old", KREBS_COMMAND_ID="old")
    assert ti.launched_by("hermes", "s", *PROCESS, machine.proc) == (None, "new")
    machine.process(51, "hermes", parent=50, CLAUDE_CODE_SESSION_ID="old", KREBS_COMMAND_ID="new")
    machine.process(50, "zellij")  # its environment cannot be read
    assert ti.launched_by("hermes", "s", "51", "900", machine.proc) == (None, None)


def test_an_agent_in_a_pane_is_the_parent_of_what_it_starts(machine):
    machine.process(41, "codex", parent=40, CLAUDE_CODE_SESSION_ID="c1")
    machine.process(40, "claude", parent=39)
    machine.process(39, "zellij")
    assert ti.launched_by("codex", "s", *PROCESS, machine.proc)[0]["native_session_id"] == "c1"


def test_a_dispatched_hermes_turn_names_its_sender(machine):
    machine.prompt("PORTAL-1 is yours", cli="hermes", native_turn="t1", platform="bloodbank", sender_id="krebs.tick")
    assert machine.krebs.sent()[0]["dispatch"] == {"platform": "bloodbank", "sender_id": "krebs.tick",
                                                   "profile": "bloodbank-pm"}


def test_a_hermes_child_does_not_take_its_processs_launcher(machine):
    machine.process(41, "hermes", CLAUDE_CODE_SESSION_ID="c1")
    machine.prompt("x", cli="hermes", sid="child", native_turn="t1", platform="subagent")
    machine.prompt("x", cli="hermes", sid="root", native_turn="t2", platform="cli", when=1)
    child, root = machine.krebs.sent()
    assert child["parent"] is None and root["parent"]["native_session_id"] == "c1"


def test_a_started_child_is_reported_as_an_edge(machine):
    payload = {"session_id": "parent", "extra": {"child_session_id": "kid", "child_subagent_id": "sa-1"}}
    assert ti.edge(payload, "hermes", machine.queue())["_hook_hub"]["reason"] == "ticket_bound"
    verb, request = machine.krebs.calls[0]
    assert (verb, request["child"], request["parent"], request["ref"], request["source"]) == (
        "session-edge", {"harness": "hermes", "native_session_id": "kid"},
        {"harness": "hermes", "native_session_id": "parent"}, "sa-1", "subagent_start")
    assert ti.edge({"session_id": "parent", "extra": {}}, "hermes", machine.queue())["_hook_hub"]["status"] == "skipped"


def test_an_edge_that_was_lost_is_sent_again(machine):
    machine.krebs.down = True
    payload = {"session_id": "parent", "extra": {"child_session_id": "kid"}}
    assert ti.edge(payload, "hermes", machine.queue())["_hook_hub"]["reason"] == "krebs_undecided"
    machine.krebs.down, machine.now = False, machine.now + 60
    machine.prompt("x", cli="hermes", sid="kid", native_turn="t1", platform="subagent", when=200)
    assert [v for v, _ in machine.krebs.calls] == ["session-edge", "session-edge", "session-intake"]


# --- what has no certified turn -------------------------------------------------------

def test_an_unsupported_identity_is_visible_and_sends_nothing(machine):
    payload = {"session_id": "s", "prompt": "x", "cwd": str(machine.work)}

    def reason(cli="claude", **environment):
        machine.environment("claude", "i")
        for name, value in environment.items():
            machine.mp.setenv(name, value)
        return ti.intake(payload, cli, machine.queue(), machine.board, machine.proc)["_hook_hub"]["reason"]

    assert reason(cli="kimi") == "harness_unknown_to_krebs"
    assert reason(BB_HOOK_AGENT_COMM="systemd") == "process_not_certified"
    assert reason(BB_HOOK_AGENT_PID="") == "process_not_certified"
    assert reason() == "turn_not_counted"
    machine.prompt("x")
    assert reason(BB_HOOK_INVOCATION_ID="another hook") == "turn_not_counted"
    machine.mp.setenv("BB_HOOK_SESSION_ID", "")
    payload.pop("session_id")
    assert reason() == "session_identity_missing"
    assert len(machine.krebs.calls) == 1


# --- once per turn, and never lost -----------------------------------------------------

def test_hermes_calls_its_hook_per_model_call_and_krebs_hears_it_once(machine):
    for n in range(3):
        last = machine.prompt("x", cli="hermes", native_turn="t1", when=n, invocation=f"call-{n}")
    assert last["reason"] == "turn_already_answered"
    assert [r["event_id"] for r in machine.krebs.sent()] == [publish_event_id("call-0")]
    machine.prompt("y", cli="hermes", native_turn="t2", when=9, invocation="call-9")
    assert [r["turn_seq"] for r in machine.krebs.sent()] == [1, 2]
    # A late callback of the first turn comes after the second one: answered from the record, and nothing moves back.
    machine.prompt("x", cli="hermes", native_turn="t1", when=10, invocation="call-10")
    assert len(machine.krebs.calls) == 2
    assert ti.read_json(machine.queue().session(ti.key_of("hermes", "s")))["operation"] == publish_event_id("call-9")


def test_a_lost_answer_is_looked_up_before_anything_is_sent_again(machine):
    machine.krebs.lose_answers = True
    assert machine.prompt("first", when=0) == {"status": "failed", "reason": "krebs_undecided", "exit_code": 1}
    machine.krebs.lose_answers, machine.now = False, machine.now + 60
    machine.prompt("second", when=60)
    assert [(r["event_id"], bool(r.get("lookup"))) for _, r in machine.krebs.calls] == [
        (publish_event_id("s:0"), False), (publish_event_id("s:0"), True), (publish_event_id("s:60"), False)]
    assert machine.pending() == []


def test_requests_left_behind_go_out_unchanged_and_in_order(machine):
    machine.krebs.down = True
    machine.prompt("first", when=0)
    machine.prompt("second", when=1)
    queued = [r["request"] for r in machine.pending()]
    assert [r["prompt"] for r in queued] == ["first", "second"]
    machine.krebs.down, machine.now = False, machine.now + 60
    machine.krebs.calls.clear()
    machine.prompt("third", when=60)
    assert machine.krebs.sent()[:2] == queued
    assert [r["prompt"] for r in machine.krebs.sent()] == ["first", "second", "third"]


def test_an_undecided_answer_is_not_asked_again_at_every_model_call(machine):
    machine.krebs.undecided.add(publish_event_id("c0"))
    for n in range(4):
        reason = machine.prompt("x", cli="hermes", native_turn="t", when=n, invocation=f"c{n}")["reason"]
    assert reason == "already_queued" and len(machine.krebs.calls) == 1
    machine.now += ti.RETRY_S + 1
    machine.krebs.undecided.clear()
    machine.prompt("x", cli="hermes", native_turn="t", when=9, invocation="c9")
    assert machine.pending() == []


def test_one_request_that_keeps_failing_does_not_hold_up_the_session(machine):
    machine.krebs.undecided.add(publish_event_id("s:0"))
    machine.prompt("stuck", when=0)
    machine.now += 1200
    machine.prompt("later", when=1200)
    assert [r["request"]["prompt"] for r in machine.pending()] == ["stuck"]
    assert machine.krebs.sent()[-1]["prompt"] == "later"


def test_a_session_that_never_prompts_again_is_picked_up_by_another(machine):
    machine.krebs.down = True
    machine.prompt("only turn", sid="gone", when=0)
    machine.krebs.down, machine.now = False, machine.now + 60
    machine.prompt("x", sid="other", when=60)
    assert machine.pending() == []
    assert set(machine.krebs.kept) == {publish_event_id("gone:0"), publish_event_id("other:60")}


def test_two_turns_of_one_millisecond_go_out_in_turn_order(machine):
    queue, key = machine.queue(), ti.key_of("hermes", "s")
    for turn, operation in ((2, "a"), (1, "b")):
        queue.add(key, ti.INTAKE, operation, at(0), {"event_id": operation, "turn_seq": turn})
    queue.work(key[:2])
    assert [r["turn_seq"] for r in machine.krebs.sent()] == [1, 2]


def test_one_undecided_request_does_not_stand_before_all_other_shards(machine):
    machine.krebs.down = True
    shard = {sid: ti.key_of("claude", sid)[:2] for sid in (f"s{n}" for n in range(40))}
    own, stuck, waiting = sorted(list(shard)[:3], key=shard.get)
    assert len({shard[s] for s in (stuck, own, waiting)}) == 3
    machine.prompt("x", sid=stuck, when=0)
    machine.prompt("x", sid=waiting, when=1)
    machine.krebs.down, machine.now = False, machine.now + 60
    machine.krebs.undecided.add(publish_event_id(f"{stuck}:0"))
    machine.prompt("x", sid=own, when=60)
    assert [r["request"]["native_session_id"] for r in machine.pending()] == [stuck]


def test_a_request_is_given_up_after_three_days_and_old_state_goes_with_it(machine):
    machine.krebs.down = True
    machine.prompt("x", when=0)
    day = machine.root / "attempts" / at(0)[:10]
    assert day.is_dir()
    machine.krebs.down = False
    machine.krebs.calls.clear()
    later = (ti.KEEP_DAYS + 2) * 86400
    machine.now += later
    for path in machine.root.glob("sessions/*"):
        os.utime(path, (1, 1))
    machine.prompt("y", sid="other", when=later)
    assert [r["prompt"] for r in machine.krebs.sent()] == ["y"]
    assert machine.pending() == [] and not day.exists()
    assert len(list(machine.root.glob("sessions/*"))) == 1


def test_what_arrives_while_another_process_works_is_done_by_that_process(machine):
    started, release = threading.Event(), threading.Event()
    answer = machine.krebs

    def slow(verb, request, timeout):
        if request["prompt"] == "first":
            started.set()
            release.wait(5)
        return answer(verb, request, timeout)

    first = ti.Queue(machine.root, slow, machine.clock)
    key = ti.key_of("claude", "s")
    first.add(key, ti.INTAKE, "op-1", at(0), {"event_id": "op-1", "prompt": "first"})
    worker = threading.Thread(target=first.work, args=(key[:2],))
    worker.start()
    assert started.wait(5)
    second = machine.queue()
    second.add(key, ti.INTAKE, "op-2", at(1), {"event_id": "op-2", "prompt": "second"})
    assert second.work(key[:2]) == {}  # does not wait for the other one
    release.set()
    worker.join(5)
    assert [r["prompt"] for r in answer.sent()] == ["first", "second"] and machine.pending() == []


@pytest.mark.parametrize("answer", [None, [], "no", {}, {"outcome": "maybe"}, {"outcome": "unknown"}])
def test_an_answer_that_is_none_leaves_the_request_queued(machine, answer):
    queue = ti.Queue(machine.root, lambda *_: answer, machine.clock)
    assert machine.prompt("x", queue=queue)["reason"] == "krebs_undecided"
    assert len(machine.pending()) == 1


@pytest.mark.parametrize("answer, reason", [
    ({"outcome": "refused", "reasons": [{"code": "turn_conflict", "text": "x"}]}, "krebs_refused_turn_conflict"),
    ({"outcome": "bad_request", "reason": "board"}, "krebs_bad_request_request")])
def test_a_refusal_is_final_and_shows_as_a_failure(machine, answer, reason):
    machine.prompt("bound", when=0)
    machine.krebs.answer = answer
    assert machine.prompt("x", when=1) == {"status": "failed", "reason": reason, "exit_code": 1}
    assert machine.pending() == []
    assert ti.read_json(machine.queue().session(ti.key_of("claude", "s")))["bound"] is True


def test_no_words_of_a_prompt_or_a_ticket_leave_the_queue(machine, capfd):
    machine.krebs.down = True
    first = machine.prompt("private words", when=0)
    machine.krebs.down, machine.now = False, machine.now + 60
    second = machine.prompt("private words", when=60)
    session = (machine.queue().session(ti.key_of("claude", "s"))).read_text()
    for text in (json.dumps([first, second]), session, "".join(capfd.readouterr())):
        assert "private" not in text and "secret title" not in text
    assert all(p.stat().st_mode & 0o077 == 0 for p in machine.root.glob("sessions/*"))


# --- the line --------------------------------------------------------------------------

def test_the_line_is_shown_once(machine):
    machine.prompt("work on BB-1")
    shown = machine.line()
    assert json.loads(shown["stdout"])["hookSpecificOutput"] == {"hookEventName": "UserPromptSubmit",
                                                                "additionalContext": "Ticket BB-1"}
    assert machine.line()["_hook_hub"]["reason"] == "nothing_to_say"


def test_an_answer_without_a_line_keeps_the_one_nobody_saw(machine):
    machine.prompt("work on BB-1", when=0)
    machine.krebs.answer = {**machine.krebs.answer, "line": None, "action": "unchanged"}
    machine.prompt("go on", when=1)
    assert "Ticket BB-1" in machine.line()["stdout"]


def test_only_the_first_prompt_of_a_session_waits(machine):
    def waited(**kw) -> tuple[float, str]:
        began = time.monotonic()
        answer = machine.line(wait_s=0.3, **kw)["_hook_hub"]["reason"]
        return time.monotonic() - began, answer

    took, reason = waited()
    assert took >= 0.3 and reason == "no_answer_yet"
    took, reason = waited(attended=False)
    assert took < 0.2 and reason == "nobody_at_the_session"
    machine.krebs.down = True
    machine.prompt("Krebs is down")
    took, reason = waited()
    assert took < 0.2 and reason == "nothing_to_say"
    machine.mp.setenv("BB_HOOK_AGENT_COMM", "systemd")


def test_the_first_prompt_gets_its_line_while_it_waits(machine):
    machine.environment("claude", "line")
    timer = threading.Timer(0.15, machine.prompt, ("work on BB-1",), {"sid": "late"})
    timer.start()
    shown = ti.line({"session_id": "late"}, "claude", "UserPromptSubmit", machine.root, 3)
    timer.join()
    assert "Ticket BB-1" in shown["stdout"]


def test_no_wait_without_a_certified_process(machine):
    machine.environment("claude", "line", process=("", ""))
    began = time.monotonic()
    answer = ti.line({"session_id": "s"}, "claude", "UserPromptSubmit", machine.root, 1)
    assert answer["_hook_hub"]["reason"] == "process_not_certified" and time.monotonic() - began < 0.5


# --- the wiring -------------------------------------------------------------------------

def test_the_shipped_rows():
    rows = {r["id"]: r for r in tomllib.loads((HUB / "handlers.toml").read_text())["handler"]}
    row, line = rows["ticket-intake"], rows["ticket-intake-line"]
    assert (row["mode"], row["on"], row["on_native"], row["enabled"]) == ("async", ["prompt_submit"], ["subagent_start"], True)
    assert row["after"] == [hub.PUBLISHER_ID]
    assert set(row["clis"]) == ti.HARNESSES
    assert row["timeout_ms"] / 1000 > ti.BUDGET_S > ti.CALL_S + ti.PROJECT_S
    assert (line["mode"], line["on"], line["enabled"]) == ("sync", ["prompt_submit"], True)
    assert line["timeout_ms"] / 1000 > ti.LINE_WAIT_S
    assert line["order"] > max(r.get("order", 0) for r in rows.values()
                               if "prompt_submit" in r.get("on", []) and r["mode"] == "sync"
                               and r["id"] not in {"ticket-intake-line", "hub-selftest"})
    # A person can sit at every CLI listed here, and only at a CLI that says so.
    assert line["clis"] == [cli for cli in sorted(ti.HARNESSES)
                            if "attended" in type(get_adapter(cli)).__dict__]


def test_only_hermes_names_a_child_session_by_this_hook():
    master = json.loads((HUB.parent / "agent-hooks/hooks.master.json").read_text())
    named = [cli for cli, agent in master["agents"].items()
             for binding in agent.get("bindings", []) if binding.get("native") == "subagent_start"]
    assert named == ["hermes"]


def test_it_is_reached_through_the_concerns_and_can_be_switched_off(machine, monkeypatch):
    monkeypatch.setenv("BB_HOOK_CLI", "claude")
    monkeypatch.setenv("BB_HOOK_NATIVE", "UserPromptSubmit")
    for concern in ("ticket-intake", "ticket-intake-line"):
        assert concerns.dispatch(concern, {"session_id": "s"})["_hook_hub"]["reason"] in {
            "process_not_certified", "nobody_at_the_session"}
    monkeypatch.setenv("TICKET_INTAKE", "off")
    assert concerns.dispatch("ticket-intake", {})["_hook_hub"]["reason"] == "intake_disabled"
