"""Fail-open process exits must not masquerade as transport receipts."""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from unittest import mock

import pytest

AGENT_HOOKS_DIR = Path(__file__).resolve().parents[2] / "agent-hooks"
sys.path.insert(0, str(AGENT_HOOKS_DIR))

from clients.base import ClientAdapter
from core.publisher import run
from core.nats_publish import SentUnacked


class Adapter(ClientAdapter):
    name = "test"
    source = "urn:test:hook"
    producer = "test-hooks"
    service = "test-hooks"
    actor_base = {"type": "agent_cli", "cli": "test", "agent_id": "test-hooks"}
    default_map = {"AfterTool": ("bloodbank.agent.tool.completed", "invocation")}

    def __init__(self, tmp):
        self._dir = tmp
        self.session_file = tmp / "session.json"

    @property
    def agent_dir(self):
        return self._dir

    def read_payload(self, argv):
        return {"session_id": "native-test-session", "prompt": "PRIVATE-CONTEXT"}

    def get_session_path(self, payload):
        return self.session_file

    def shape_data(self, session, ce_type, hook_name, payload, argv):
        return {"session_id": session.session_id}


@pytest.mark.parametrize("enabled,error,want,reason", [
    ("true", None, "succeeded", None),
    ("true", OSError("private transport endpoint"), "failed", "transport_failed"),
    ("false", None, "skipped", "publisher_disabled"),
])
def test_report_disambiguates_sent_failed_and_disabled(tmp_path, monkeypatch, enabled, error, want, reason):
    monkeypatch.setenv("BLOODBANK_ENABLED", enabled)
    monkeypatch.delenv("BLOODBANK_HOOK_STRICT", raising=False)
    report = {}
    with mock.patch("core.publisher._asm_observe"), mock.patch("core.publisher.publish_stored", side_effect=error, return_value={"stream": "BLOODBANK_EVENTS", "seq": 1}) as publish:
        code = run(Adapter(tmp_path), ["publish.py", "AfterTool"], report=report)
    assert code == 0
    assert report["status"] == want
    assert report["reason"] == reason
    assert report["event_type"] == "bloodbank.agent.tool.completed"
    assert "PRIVATE-CONTEXT" not in json.dumps(report)
    assert "private transport endpoint" not in json.dumps(report)
    assert bool(publish.call_count) == (enabled == "true")
    if want == "succeeded":
        assert (report["publish_status"], report["stream"], report["seq"]) == ("stored", "BLOODBANK_EVENTS", 1)
        envelope = json.loads(publish.call_args.args[1])
        assert report["event_id"] == envelope["id"]
        assert str(uuid.UUID(envelope["correlationid"])) == envelope["correlationid"]
        assert envelope["correlationid"] == str(uuid.uuid5(uuid.NAMESPACE_URL, "bloodbank:test:native-test-session"))
        assert envelope["data"]["session_id"] == "native-test-session"


@pytest.mark.parametrize("strict,exit_code", [("0", 0), ("1", 1)])
def test_sent_unacked_report_is_not_loss_or_storage(tmp_path, monkeypatch, strict, exit_code):
    monkeypatch.setenv("BLOODBANK_ENABLED", "true")
    monkeypatch.setenv("BLOODBANK_HOOK_STRICT", strict)
    report = {}
    with mock.patch("core.publisher._asm_observe"), mock.patch("core.publisher.publish_stored", side_effect=SentUnacked()):
        assert run(Adapter(tmp_path), ["publish.py", "AfterTool"], report=report) == exit_code
    assert report["publish_status"] == "sent_unacked"
    assert "stream" not in report and "seq" not in report


def test_unsupported_native_event_reports_skip(tmp_path):
    report = {}
    with mock.patch("core.publisher._asm_observe"), mock.patch("core.publisher.publish_stored", return_value={"stream": "BLOODBANK_EVENTS", "seq": 1}) as publish:
        assert run(Adapter(tmp_path), ["publish.py", "unsupported"], report=report) == 0
    assert report["status"] == "skipped"
    assert report["reason"] == "unsupported_hook"
    publish.assert_not_called()


def _published_time(tmp_path, monkeypatch, observed):
    monkeypatch.setenv("BLOODBANK_ENABLED", "true")
    monkeypatch.delenv("BLOODBANK_HOOK_STRICT", raising=False)
    if observed is None:
        monkeypatch.delenv("BB_HOOK_OBSERVED_AT", raising=False)
    else:
        monkeypatch.setenv("BB_HOOK_OBSERVED_AT", observed)
    with mock.patch("core.publisher._asm_observe"), mock.patch("core.publisher.publish_stored", return_value={"stream": "BLOODBANK_EVENTS", "seq": 1}) as publish:
        assert run(Adapter(tmp_path), ["publish.py", "AfterTool"], report={}) == 0
    return json.loads(publish.call_args.args[1])["time"]


def test_envelope_time_is_when_the_hook_was_observed_not_when_it_published(tmp_path, monkeypatch):
    """DW-55: the hub publishes after a per-session lock and a slot queue (p99 44 s on
    2026-12-05); CloudEvents `time` is the occurrence, so it is the hub's receipt time."""
    from datetime import datetime, timedelta, timezone
    observed = (datetime.now(timezone.utc) - timedelta(seconds=13)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    assert _published_time(tmp_path, monkeypatch, observed) == observed
    import os
    assert "BB_HOOK_OBSERVED_AT" not in os.environ  # consumed; nothing the publisher spawns inherits it


@pytest.mark.parametrize("observed", [None, "", "yesterday", "2999-01-01T00:00:00.000Z", "2020-01-01T00:00:00.000Z",
                                      "2026-12-05T17:17:50.745"])
def test_an_unusable_observed_time_falls_back_to_publish_time(tmp_path, monkeypatch, observed):
    from datetime import datetime, timezone
    stamped = datetime.fromisoformat(_published_time(tmp_path, monkeypatch, observed).replace("Z", "+00:00"))
    assert abs((datetime.now(timezone.utc) - stamped).total_seconds()) < 5


# --- a pinned envelope id: a replayed publication is the same event (DW-55 open item 1) ---

def _published_envelope(tmp_path, monkeypatch, pinned, adapter=None, hook="AfterTool"):
    monkeypatch.setenv("BLOODBANK_ENABLED", "true")
    monkeypatch.delenv("BLOODBANK_HOOK_STRICT", raising=False)
    if pinned is None:
        monkeypatch.delenv("BB_HOOK_EVENT_ID", raising=False)
    else:
        monkeypatch.setenv("BB_HOOK_EVENT_ID", pinned)
    report = {}
    with mock.patch("core.publisher._asm_observe"), mock.patch("core.publisher.publish_stored", return_value={"stream": "BLOODBANK_EVENTS", "seq": 1}) as publish:
        assert run(adapter or Adapter(tmp_path), ["publish.py", hook], report=report) == 0
    envelope = json.loads(publish.call_args.args[1])
    assert report["event_id"] == envelope["id"]
    return envelope


def test_the_hub_pins_the_envelope_id_so_a_replay_is_the_same_event(tmp_path, monkeypatch):
    """hook-hub gives the publisher uuid5(invocation) as BB_HOOK_EVENT_ID. A publisher the stop killed before
    its event reached the broker publishes under that id on replay; one that had already published sends
    nothing again (the session ledger; tests/test_publish_replay_idempotent.py in agent-hooks)."""
    import os
    pinned = str(uuid.uuid4())
    monkeypatch.setenv("BLOODBANK_ENABLED", "true")
    monkeypatch.delenv("BLOODBANK_HOOK_STRICT", raising=False)
    monkeypatch.setenv("BB_HOOK_EVENT_ID", pinned)
    with mock.patch("core.publisher._asm_observe"), mock.patch("core.publisher.publish_stored", side_effect=OSError("down")):
        run(Adapter(tmp_path), ["publish.py", "AfterTool"], report={})  # killed before the broker took it
    assert "BB_HOOK_EVENT_ID" not in os.environ  # consumed; nothing the publisher spawns inherits it
    again = _published_envelope(tmp_path, monkeypatch, pinned)
    assert again["id"] == pinned
    monkeypatch.setenv("BB_HOOK_EVENT_ID", pinned)
    report = {}
    with mock.patch("core.publisher._asm_observe"), mock.patch("core.publisher.publish_stored", return_value={"stream": "BLOODBANK_EVENTS", "seq": 1}) as publish:
        assert run(Adapter(tmp_path), ["publish.py", "AfterTool"], report=report) == 0
    publish.assert_not_called()  # a second replay: already published
    assert report["status"] == "succeeded" and report["event_id"] == pinned


@pytest.mark.parametrize("pinned", [None, "", "not-a-uuid", "../../etc", "123"])
def test_an_absent_or_malformed_pinned_id_gets_a_fresh_uuid(tmp_path, monkeypatch, pinned):
    envelope = _published_envelope(tmp_path, monkeypatch, pinned)
    assert str(uuid.UUID(envelope["id"])) == envelope["id"]
    assert envelope["id"] != pinned


def test_an_adapter_chosen_id_still_wins(tmp_path, monkeypatch):
    class SessionAdapter(Adapter):
        default_map = {"SessionStart": ("bloodbank.agent.session.started", "session")}

    envelope = _published_envelope(tmp_path, monkeypatch, str(uuid.uuid4()), SessionAdapter(tmp_path), "SessionStart")
    assert envelope["id"] == envelope["correlationid"]  # session.started self-roots
