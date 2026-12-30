from __future__ import annotations

import json
import os
import subprocess
import time
import sqlite3
import pytest
import sys
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import asm
from core.binding_turns import account


def test_turn_accounting_is_per_incarnation_and_replay_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert account("claude", "session", "10:100", "one", "t1", True) == (1, "t1", "10:100")
    assert account("claude", "session", "10:100", "two", "t2", True) == (2, "t2", "10:100")
    assert account("claude", "session", "uncertified", "one", "later", True) == (1, "t1", "10:100")
    assert account("claude", "session", "10:100", "three", "later", False) == (2, "t2", "10:100")
    assert account("claude", "session", "10:101", "four", "t4", True) == (1, "t4", "10:101")
    assert account("claude", "session", "uncertified", "five", "t5", True) == (1, "t5", "uncertified")


def test_capacity_preserves_old_results_and_refuses_unbounded_new_entries(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("BB_BINDING_LEDGER_CAPACITY", "2")
    assert account("claude", "s", "10:100", "one", "t1", True) == (1, "t1", "10:100")
    assert account("claude", "s", "10:100", "two", "t2", True) == (2, "t2", "10:100")
    with pytest.raises(RuntimeError, match="capacity"):
        account("claude", "s", "10:100", "three", "t3", True)
    assert account("claude", "s", "uncertified", "one", "different", True) == (1, "t1", "10:100")
    db = tmp_path / "33god/agent-hooks/claude/binding-turns.sqlite3"
    with sqlite3.connect(db) as con:
        assert con.execute("select count(*) from invocation").fetchone()[0] == 2
        assert con.execute("select seq from binding").fetchone()[0] == 2


def test_stale_hint_does_not_override_captured_agent(monkeypatch):
    monkeypatch.setenv("BB_HOOK_PARENT_PID", "9")
    monkeypatch.setenv("BB_HOOK_AGENT_PID", "10")
    monkeypatch.setenv("BB_HOOK_AGENT_START", "100")
    monkeypatch.setenv("CLAUDE_PID", "20")
    with mock.patch.object(asm, "proc_stat", side_effect=lambda p: {10: ("claude", 1, 100), 20: ("claude", 1, 200)}.get(p)):
        assert asm.resolve_scope("claude", {}) == ("claude:p:10.100", "proc-captured", 10, 100)


def test_long_native_ids_do_not_collide():
    assert asm.session_scope("claude", "a" * 96 + "x") != asm.session_scope("claude", "a" * 96 + "y")


def test_real_client_capture_spool_after_exit_and_pid_reuse(tmp_path, monkeypatch):
    from clients import get_adapter
    from core import publisher
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "hook-hub"))
    from publish_spool import PublishSpool, spool_entry, publish_event_id
    client = root / "hook-hub/client/bb-hook"
    child = subprocess.Popen([sys.executable, "-c", "import ctypes,time; ctypes.CDLL(None).prctl(15,b'claude',0,0,0); time.sleep(30)"])
    try:
        for _ in range(100):
            stat = asm.proc_stat(child.pid)
            if stat and stat[0] == "claude":
                break
            time.sleep(.01)
        assert stat and stat[0] == "claude"
        env = dict(os.environ, BB_HOOK_CALLER_PID=str(child.pid), BB_HOOK_HUB="on")
        script = "import runpy,json; m=runpy.run_path(" + repr(str(client)) + "); print(json.dumps(m['agent_process']()))"
        capture = json.loads(subprocess.check_output([sys.executable, "-c", script], env=env))
        assert capture == {"agent_pid": child.pid, "agent_start": str(stat[2])}
        req = {"cli": "claude", "native": "UserPromptSubmit", "invocation_id": "owned-test", "parent_pid": child.pid,
               "payload": {"session_id": "native"}, **capture}
        spool = PublishSpool(tmp_path / "spool")
        spool.write([spool_entry(req, "prompt_submit", {"id": "bloodbank-publisher"}, state="queued", replays=0)])
        child.terminate(); child.wait(timeout=5)
        entries, _, bad = PublishSpool(tmp_path / "spool").load()
        assert not bad and entries[0]["request"]["agent_start"] == str(stat[2])
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        monkeypatch.setenv("BB_HOOK_HUB", "off")
        monkeypatch.setenv("BLOODBANK_ASM", "false")
        monkeypatch.setenv("BLOODBANK_ENABLED", "true")
        monkeypatch.setenv("BB_HOOK_PARENT_PID", str(child.pid))
        monkeypatch.setenv("BB_HOOK_AGENT_PID", str(child.pid))
        monkeypatch.setenv("BB_HOOK_AGENT_START", str(stat[2]))
        monkeypatch.setenv("BB_HOOK_EVENT_ID", publish_event_id("owned-test"))
        monkeypatch.setattr(asm, "proc_stat", lambda pid: ("claude", 1, stat[2] + 1) if pid == child.pid else None)
        assert asm.resolve_scope("claude", {"session_id": "native"})[1] == "sid"
        adapter = get_adapter("claude")
        monkeypatch.setattr(adapter, "read_payload", lambda _: {"session_id": "native", "cwd": str(tmp_path)})
        monkeypatch.setattr(adapter, "log", lambda _: None)
        sent = []
        monkeypatch.setattr(publisher, "nats_publish", lambda _s, b, **_k: sent.append(json.loads(b)))
        assert publisher.run(adapter, ["publish.py", "UserPromptSubmit"]) == 0
        assert sent[0]["data"]["session_incarnation"] == "uncertified"
        assert "turn_seq" not in sent[0]["data"]
    finally:
        if child.poll() is None:
            child.terminate(); child.wait(timeout=5)


def test_publisher_declines_sequences_across_real_sqlite_failure_and_recovery(tmp_path, monkeypatch):
    from clients import get_adapter
    from core import publisher
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("BLOODBANK_ASM", "false")
    monkeypatch.setenv("BB_HOOK_HUB", "off")
    monkeypatch.setenv("BLOODBANK_ENABLED", "true")
    account("claude", "other", "10:100", "init", "t0", True)
    db = tmp_path / "33god/agent-hooks/claude/binding-turns.sqlite3"
    adapter = get_adapter("claude")
    monkeypatch.setattr(adapter, "read_payload", lambda _: {"session_id": "s", "cwd": str(tmp_path)})
    monkeypatch.setattr(adapter, "log", lambda _: None)
    sent = []
    monkeypatch.setattr(publisher, "nats_publish", lambda _s, b, **_k: sent.append(json.loads(b)))
    with sqlite3.connect(db) as con:
        con.execute("BEGIN EXCLUSIVE")
        monkeypatch.setenv("BB_HOOK_EVENT_ID", str(uuid.uuid4()))
        assert publisher.run(adapter, ["publish.py", "UserPromptSubmit"]) == 0
    monkeypatch.setenv("BB_HOOK_EVENT_ID", str(uuid.uuid4()))
    assert publisher.run(adapter, ["publish.py", "UserPromptSubmit"]) == 0
    assert all(e["data"]["session_incarnation"] == "uncertified" and "turn_seq" not in e["data"] for e in sent)


def test_hermes_repeated_llm_call_does_not_certify_fake_turns(tmp_path, monkeypatch):
    from clients import get_adapter
    from core import publisher
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("BLOODBANK_ASM", "false")
    monkeypatch.setenv("BB_HOOK_HUB", "off")
    monkeypatch.setenv("BLOODBANK_ENABLED", "true")
    adapter = get_adapter("hermes")
    monkeypatch.setattr(adapter, "get_session_path", lambda _: tmp_path / "hermes.json")
    monkeypatch.setattr(adapter, "read_payload", lambda _: {"session_id": "s", "turn_id": "turn-a", "cwd": str(tmp_path)})
    monkeypatch.setattr(adapter, "log", lambda _: None)
    sent = []
    monkeypatch.setattr(publisher, "nats_publish", lambda _s, b, **_k: sent.append(json.loads(b)))
    for _ in range(2):
        monkeypatch.setenv("BB_HOOK_EVENT_ID", str(uuid.uuid4()))
        assert publisher.run(adapter, ["publish.py", "pre_llm_call"]) == 0
    assert len(sent) == 2
    assert all(e["data"]["session_incarnation"] == "uncertified" and "turn_seq" not in e["data"] for e in sent)


def test_publisher_declines_uncertifiable_binding_even_after_recovery(tmp_path, monkeypatch):
    from clients import get_adapter
    from core import publisher
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("BLOODBANK_ASM", "false")
    monkeypatch.setenv("BB_HOOK_HUB", "off")
    monkeypatch.setenv("BLOODBANK_ENABLED", "true")
    adapter = get_adapter("claude")
    sid = "s" * 130
    monkeypatch.setattr(adapter, "read_payload", lambda _: {"session_id": sid, "cwd": str(tmp_path), "prompt": "hello"})
    monkeypatch.setattr(adapter, "log", lambda _: None)
    sent = []
    monkeypatch.setattr(publisher, "nats_publish", lambda subject, body, **kwargs: sent.append(json.loads(body)))
    monkeypatch.setattr(asm, "resolve_scope", lambda *_: ("claude:p:10.100", "proc-captured", 10, 100))
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    for eid in (first, second, first):
        monkeypatch.setenv("BB_HOOK_EVENT_ID", eid)
        monkeypatch.setenv("BB_HOOK_OBSERVED_AT", publisher.now_iso())
        assert publisher.run(adapter, ["publish.py", "UserPromptSubmit"]) == 0
    assert all("turn_seq" not in e["data"] for e in sent)
    assert all("submitted_at" not in e["data"] for e in sent)
    assert sent[0]["data"]["native_session_id"] == sid
    assert all(e["data"]["session_incarnation"] == "uncertified" for e in sent)
