from __future__ import annotations

import json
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


def test_stale_hint_does_not_override_captured_agent(monkeypatch):
    monkeypatch.setenv("BB_HOOK_PARENT_PID", "9")
    monkeypatch.setenv("BB_HOOK_AGENT_PID", "10")
    monkeypatch.setenv("BB_HOOK_AGENT_START", "100")
    monkeypatch.setenv("CLAUDE_PID", "20")
    with mock.patch.object(asm, "proc_stat", side_effect=lambda p: {10: ("claude", 1, 100), 20: ("claude", 1, 200)}.get(p)):
        assert asm.resolve_scope("claude", {}) == ("claude:p:10.100", "proc-captured", 10, 100)


def test_long_native_ids_do_not_collide():
    assert asm.session_scope("claude", "a" * 96 + "x") != asm.session_scope("claude", "a" * 96 + "y")


def test_publisher_emits_binding_and_replays_old_prompt(tmp_path, monkeypatch):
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
    assert [e["data"]["turn_seq"] for e in sent] == [1, 2, 1]
    assert sent[0]["data"]["submitted_at"] == sent[0]["time"]
    assert sent[2]["data"]["submitted_at"] == sent[0]["data"]["submitted_at"]
    assert sent[0]["data"]["native_session_id"] == sid
    assert sent[0]["data"]["session_incarnation"] == "10:100"
