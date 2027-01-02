"""Which agent process holds a session and which of its turns this is (BB-33; krebs-i19-authority/3 §5.4).

`turn_seq` counts the prompt submits the hub accepted for one process, in the order it accepted them. The hub
says when it accepted a hook (BB_HOOK_OBSERVED_AT) and bb-hook says which process was waiting for it
(BB_HOOK_AGENT_PID, _START, _COMM); without both there is no number.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

HERE = Path(__file__).resolve().parents[1]
HUB = HERE.parent / "hook-hub"
sys.path[:0] = [str(HERE), str(HUB)]

from clients import get_adapter  # noqa: E402
from core import asm, publisher, session as session_module  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)


def at(seconds: float) -> str:
    return (NOW + timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Producer:
    """The publisher as the hub runs it: one call per hook, all facts in the environment."""

    def __init__(self, monkeypatch, tmp_path, cli="claude", sid="s"):
        self.mp, self.home, self.sid, self.sent = monkeypatch, tmp_path, sid, []
        self.adapter = get_adapter(cli)
        for key, value in (("XDG_STATE_HOME", str(tmp_path)), ("HOME", str(tmp_path)), ("BLOODBANK_ASM", "false"),
                           ("BB_HOOK_HUB", "off"), ("BLOODBANK_ENABLED", "true")):
            monkeypatch.setenv(key, value)
        if cli == "hermes":
            monkeypatch.setattr(self.adapter, "get_session_path", lambda _: tmp_path / "hermes.json")
        monkeypatch.setattr(self.adapter, "log", print)
        monkeypatch.setattr(publisher, "publish_stored", self.stored)

    def stored(self, _subject, body, **_kw):
        self.sent.append(json.loads(body))
        return {"stream": "TEST", "seq": len(self.sent)}

    def hook(self, native, when=None, *, process=(10, 100, "claude"), event_id=None, **payload):
        pid, start, comm = process
        for key, value in (("BB_HOOK_AGENT_PID", pid), ("BB_HOOK_AGENT_START", start), ("BB_HOOK_AGENT_COMM", comm),
                           ("BB_HOOK_EVENT_ID", event_id or uuid.uuid4()), ("BB_HOOK_OBSERVED_AT", when or "")):
            self.mp.setenv(key, str(value))
        self.mp.setattr(self.adapter, "read_payload",
                        lambda _: {"session_id": self.sid, "cwd": str(self.home), "prompt": "hi", **payload})
        before = len(self.sent)
        assert publisher.run(self.adapter, ["publish.py", native]) == 0
        return self.sent[before]["data"] if len(self.sent) > before else None

    def submit(self, when, **kw):
        return self.hook("UserPromptSubmit", when, **kw)


@pytest.fixture
def claude(monkeypatch, tmp_path):
    return Producer(monkeypatch, tmp_path)


def turn(data):
    return data.get("session_incarnation"), data.get("turn_seq"), data.get("submitted_at")


def test_turns_count_up_per_process_and_the_reply_names_the_turn_it_ends(claude):
    first = claude.submit(at(0))
    assert (first["harness"], first["native_session_id"]) == ("claude", "s")
    assert turn(first) == ("10:100", 1, at(0))
    assert turn(claude.hook("Stop", at(5))) == ("10:100", 1, at(0))
    assert turn(claude.submit(at(10))) == ("10:100", 2, at(10))
    # The same session resumed by another process starts again at 1.
    assert turn(claude.submit(at(20), process=(11, 200, "claude"))) == ("11:200", 1, at(20))


def test_session_events_name_the_process_and_no_turn(claude):
    for native in ("SessionStart", "SessionEnd"):
        data = claude.hook(native, at(0), source="startup", reason="exit")
        assert data["session_incarnation"] == "10:100" and data["native_session_id"] == "s"
        assert "turn_seq" not in data and "submitted_at" not in data


def test_other_events_carry_none_of_it(claude):
    data = claude.hook("PreToolUse", at(0), tool_name="Bash", tool_input={"command": "ls"})
    assert not {"harness", "native_session_id", "session_incarnation", "turn_seq"} & set(data)


def test_a_compaction_or_resume_in_the_same_process_keeps_counting(claude):
    claude.submit(at(0))
    for source in ("compact", "resume", "startup"):
        claude.hook("SessionStart", at(1), source=source)
    assert turn(claude.submit(at(2)))[1] == 2


def test_a_replayed_publication_gets_the_number_it_had(claude):
    event_id = str(uuid.uuid4())
    with mock.patch.object(publisher, "publish_stored", side_effect=OSError("bus down")):
        assert claude.submit(at(0), event_id=event_id) is None
    assert turn(claude.submit(at(0), event_id=event_id)) == ("10:100", 1, at(0))
    assert turn(claude.submit(at(5))) == ("10:100", 2, at(5))


def test_a_submit_from_before_the_last_counted_one_gets_no_number(claude):
    claude.submit(at(10))
    late = claude.submit(at(3))
    assert late["session_incarnation"] == "10:100" and "turn_seq" not in late
    assert turn(claude.submit(at(20)))[1] == 2


def test_two_processes_in_one_session_never_share_a_number(claude):
    other = (11, 200, "claude")
    seen = [turn(claude.submit(at(n), process=who))[:2] for n, who in enumerate(
        ((10, 100, "claude"), other, (10, 100, "claude"), other))]
    assert seen == [("10:100", 1), ("11:200", 1), ("10:100", 2), ("11:200", 2)]


def test_a_retry_keeps_its_number_after_a_newer_submit_went_out(claude):
    event_id = str(uuid.uuid4())
    with mock.patch.object(publisher, "publish_stored", side_effect=OSError("bus down")):
        claude.submit(at(0), event_id=event_id)
    assert turn(claude.submit(at(5))) == ("10:100", 2, at(5))
    assert turn(claude.submit(at(0), event_id=event_id)) == ("10:100", 1, at(0))
    assert turn(claude.submit(at(9)))[1] == 3


def test_a_late_reply_is_of_the_turn_it_names(monkeypatch, tmp_path):
    codex = Producer(monkeypatch, tmp_path, "codex")
    process = (30, 400, "codex")
    for n, name in enumerate("ab"):
        codex.submit(at(n), process=process, turn_id=name)
    assert turn(codex.hook("Stop", at(5), process=process, turn_id="a")) == ("30:400", 1, at(0))
    assert turn(codex.hook("Stop", at(6), process=process, turn_id="never-seen")) == ("30:400", None, None)


@pytest.mark.parametrize("process", [("", "", ""), (10, "", "claude"), (10, 100, ""), (10, 100, "zellij"), (10, 100, "systemd"),
                                     (10, 100, "claude-desktop"), (0, 100, "claude"), ("10\n", 100, "claude")])
def test_an_ancestor_that_is_not_this_cli_certifies_nothing(claude, process):
    data = claude.submit(at(0), process=process)
    assert data["session_incarnation"] == "uncertified"
    assert "turn_seq" not in data and "submitted_at" not in data


def test_a_submit_whose_time_is_unknown_is_not_counted(claude):
    for when in (None, "garbage", at(3600 * 24), at(-3600 * 24)):
        data = claude.submit(when)
        assert data["session_incarnation"] == "10:100" and "turn_seq" not in data
    assert turn(claude.submit(at(0)))[1] == 1


def test_a_number_that_could_not_be_saved_is_not_given_out(claude):
    claude.submit(at(0))
    with mock.patch.object(session_module.os, "replace", side_effect=OSError("disk full")):
        lost = claude.submit(at(5))
    assert "turn_seq" not in lost
    assert turn(claude.submit(at(10)))[1:] == (2, at(10))


def test_hermes_calls_its_hook_once_per_model_call_and_that_is_one_turn(monkeypatch, tmp_path):
    hermes = Producer(monkeypatch, tmp_path, "hermes")
    gateway = (20, 300, "hermes")
    calls = [hermes.hook("pre_llm_call", at(n), process=gateway, turn_id="turn-a") for n in (0, 4, 9)]
    assert [turn(c) for c in calls] == [("20:300", 1, at(0))] * 3
    assert turn(hermes.hook("pre_llm_call", at(20), process=gateway, turn_id="turn-b")) == ("20:300", 2, at(20))


def test_invocation_lookup_preserves_first_event_and_old_entries(tmp_path):
    state = session_module.SessionState(tmp_path / "session.json", native_id="session")
    state.begin_turn("native", event_id="first", incarnation="10:100", submitted_at=at(0))
    state.begin_turn("native", event_id="second", incarnation="10:100", submitted_at=at(1))
    expected = {"turn_seq": 1, "submitted_at": at(0), "event_id": "first"}
    assert state.invocation_turn("10:100", native_turn_id="native") == expected
    assert state.invocation_turn("10:100", event_id="first") == expected
    assert state.invocation_turn("10:100", event_id="second") == {}
    assert state.invocation_turn("11:100", native_turn_id="native") == {}
    state._data["bound_turns"]["10:100"]["recent"][0].pop("event_id")
    assert state.invocation_turn("10:100", native_turn_id="native") == {
        "turn_seq": 1, "submitted_at": at(0)}


def test_protected_work_keeps_its_numbers_and_loses_its_words(claude):
    (claude.home / ".no-operator-memory").write_text("")
    data = claude.submit(at(0), prompt="the client's words")
    assert turn(data) == ("10:100", 1, at(0))
    assert "the client's words" not in json.dumps(data)


# --- which process it was: bb-hook, the spool and the state machine ------------------------------


def test_a_stale_pid_hint_does_not_override_the_captured_agent(monkeypatch):
    for key, value in (("BB_HOOK_PARENT_PID", "9"), ("BB_HOOK_AGENT_PID", "10"), ("BB_HOOK_AGENT_START", "100"), ("CLAUDE_PID", "20")):
        monkeypatch.setenv(key, value)
    with mock.patch.object(asm, "proc_stat", side_effect=lambda p: {10: ("claude", 1, 100), 20: ("claude", 1, 200)}.get(p)):
        assert asm.resolve_scope("claude", {}) == ("claude:p:10.100", "proc-captured", 10, 100)


@pytest.mark.parametrize(("cli", "comm"), [("claude", "claude-desktop"), ("codex", "codex-update-ma"), ("copilot", "ghostty")])
def test_a_program_whose_name_only_begins_like_the_cli_is_no_agent(cli, comm):
    assert not asm._matches(comm, cli) and asm._matches(cli, cli)


def test_a_versioned_binary_is_the_agent_its_install_directory_names(monkeypatch):
    for key, value in (("BB_HOOK_AGENT_PID", "10"), ("BB_HOOK_AGENT_START", "100"), ("BB_HOOK_AGENT_COMM", "claude")):
        monkeypatch.setenv(key, value)
    with mock.patch.object(asm, "proc_stat", side_effect=lambda p: {10: ("2.1.358", 1, 100)}.get(p)):
        assert asm.resolve_scope("claude", {}) == ("claude:p:10.100", "proc-captured", 10, 100)


def test_long_native_ids_do_not_collide():
    assert asm.session_scope("claude", "a" * 96 + "x") != asm.session_scope("claude", "a" * 96 + "y")


def capture(pid):
    script = f"import runpy, json; print(json.dumps(runpy.run_path({str(HUB / 'client/bb-hook')!r})['agent_process']()))"
    env = dict(os.environ, BB_HOOK_CALLER_PID=str(pid), BB_HOOK_HUB="on")
    return json.loads(subprocess.check_output([sys.executable, "-c", script], env=env))


@pytest.fixture
def agent(tmp_path):
    """Start a process whose /proc name is `comm`; with `exe`, a copy of a shell installed there."""
    started = []

    def start(comm, exe=None):
        code = f"import ctypes,time; ctypes.CDLL(None).prctl(15,{comm.encode()!r},0,0,0); time.sleep(30)"
        if exe:
            exe.parent.mkdir(parents=True)
            exe.write_bytes(Path("/bin/sh").read_bytes())
            exe.chmod(0o755)
        child = subprocess.Popen([str(exe), "-c", "read line"] if exe else [sys.executable, "-c", code], stdin=subprocess.PIPE)
        started.append(child)
        for _ in range(300):
            if (stat := asm.proc_stat(child.pid)) and stat[0] == comm:
                return child, stat
            time.sleep(0.01)
        raise AssertionError(f"{comm} never appeared")

    yield start
    for child in started:
        child.kill()
        child.wait(timeout=5)


def test_bb_hook_reads_the_agent_and_the_spool_keeps_it_after_the_agent_exits(claude, agent, tmp_path):
    from publish_spool import PublishSpool, spool_entry

    child, stat = agent("claude")
    captured = capture(child.pid)
    assert captured == {"agent_pid": child.pid, "agent_start": str(stat[2]), "agent_comm": "claude"}
    request = {"cli": "claude", "native": "UserPromptSubmit", "invocation_id": "x", "parent_pid": child.pid, "payload": {}, **captured}
    PublishSpool(tmp_path / "spool").write([spool_entry(request, "prompt_submit", {"id": "bloodbank-publisher"}, state="queued", replays=0)])
    child.kill()
    child.wait(timeout=5)
    entries, _, bad = PublishSpool(tmp_path / "spool").load()
    kept = entries[0]["request"]
    assert not bad and asm.proc_stat(child.pid) is None
    # Published after the agent is gone: the process it read then is still the answer.
    data = claude.submit(at(0), process=(kept["agent_pid"], kept["agent_start"], kept["agent_comm"]))
    assert turn(data) == (f"{child.pid}:{stat[2]}", 1, at(0))


def test_bb_hook_names_a_versioned_binary_by_its_install_directory(agent, tmp_path):
    child, stat = agent("2.1.358", tmp_path / "share/claude/versions/2.1.358")
    assert capture(child.pid) == {"agent_pid": child.pid, "agent_start": str(stat[2]), "agent_comm": "claude"}
