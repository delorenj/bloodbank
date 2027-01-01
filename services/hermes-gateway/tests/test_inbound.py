"""messaging.<platform>.received: one fact per message a person sends a Hermes bot (BB-50)."""

import sys
import threading
from datetime import datetime, timezone
from enum import Enum
from types import SimpleNamespace

import pytest
from bloodbank_hermes_gateway import inbound


class Platform(Enum):
    TELEGRAM = "telegram"
    SLACK = "slack"
    WEBHOOK = "webhook"
    BLOODBANK = "bloodbank"


@pytest.fixture
def sent(monkeypatch):
    """Everything the callback publishes; the real bus is never reached."""
    events = []
    monkeypatch.setattr(inbound, "publish", events.append)
    monkeypatch.setattr(inbound, "_publisher", inbound.Publisher())
    monkeypatch.setattr(inbound, "RETRY_DELAYS_S", (0.0, 0.0))
    monkeypatch.delenv("BLOODBANK_ENABLED", raising=False)
    return events


def message(text="hello", *, platform=Platform.TELEGRAM, profile="research", message_id="64", bot="research_bot", **over):
    source = SimpleNamespace(platform=platform, profile=profile, chat_id="1001", thread_id=None, user_id="1001",
                             user_name="Ada")
    for key in ("chat_id", "thread_id", "user_id", "user_name"):
        if key in over:
            setattr(source, key, over.pop(key))
    return SimpleNamespace(**{
        "text": text, "source": source, "message_id": message_id, "internal": False, "edit_revision": None,
        "raw_message": SimpleNamespace(get_bot=lambda: SimpleNamespace(username=bot)),
        "timestamp": datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc), **over})


def receive(*events):
    for event in events:
        assert inbound.pre_gateway_dispatch(event=event, gateway=object(), session_store=None) is None
    inbound._publisher.join()


def test_a_telegram_message_is_stored_with_who_sent_it_to_which_bot(sent):
    receive(message("what broke last night?"))

    (event,) = sent
    assert event["type"] == "bloodbank.messaging.telegram.received"
    assert event["subject"] == "bloodbank.evt.messaging.telegram.received"
    assert event["producer"] == "hermes-agent:research"
    assert event["ordering_key"] == "messaging:telegram:1001"
    assert event["id"] == event["correlationid"] == event["causationid"]
    assert event["data"] == {
        "schema_version": 1,
        "direction": "inbound",
        "sender": {"handle": "1001", "display_name": "Ada"},
        "recipient": {"handle": "@research_bot", "display_name": "research"},
        "content": {"text": "what broke last night?", "format": "plain"},
        "received_at": "2027-01-01T12:00:00.000Z",
        "message_id": "research:1001:64",
        "thread_id": "1001",
    }


def test_a_slash_command_and_a_message_into_a_topic_are_messages_too(sent):
    receive(message("/stop", message_id="65"), message("go on", message_id="66", thread_id="7"))

    assert [event["data"]["content"]["text"] for event in sent] == ["/stop", "go on"]
    assert sent[1]["data"]["thread_id"] == "1001:7"
    assert sent[1]["ordering_key"] == "messaging:telegram:1001:7"


def test_the_same_message_is_one_event_and_two_bots_same_number_are_two(sent):
    receive(message(), message(), message(profile="operations"), message(edit_revision="2"))

    ids = [event["id"] for event in sent]
    assert ids[0] == ids[1]
    assert len(set(ids)) == 3
    assert [event["data"]["message_id"] for event in sent] == [
        "research:1001:64", "research:1001:64", "operations:1001:64", "research:1001:64"]


@pytest.mark.parametrize("event", [
    message(platform=Platform.BLOODBANK),
    message(platform=Platform.WEBHOOK),
    message(internal=True),
    message(message_id=None),
])
def test_what_no_person_sent_on_a_chat_platform_is_not_a_message(sent, event):
    receive(event)
    assert sent == []


def test_a_message_without_a_profile_or_a_name_belongs_to_the_default_bot(sent):
    def no_bot():
        raise RuntimeError("no bot attached")

    receive(message(platform=Platform.SLACK, profile=None, user_id=None, user_name=None,
                    raw_message=SimpleNamespace(get_bot=no_bot)))

    (event,) = sent
    assert event["type"] == "bloodbank.messaging.slack.received"
    assert event["producer"] == "hermes-agent:default"
    assert event["data"]["sender"] == {"handle": "1001"}
    assert event["data"]["recipient"]["handle"] == "default"


def test_a_secret_and_an_opted_out_workspace_do_not_reach_the_bus(sent, monkeypatch, tmp_path):
    key = "sk-" + "a1b2c3d4" * 4
    receive(message(f"use {key} for it"))
    (tmp_path / ".no-operator-memory").touch()
    monkeypatch.setattr(sys.modules["hermes_cli.plugin_session"], "session_cwd", lambda: str(tmp_path / "repo"))
    receive(message("the client's words", message_id="65"))

    assert sent[0]["data"]["content"]["text"] == "use [redacted:api_key] for it"
    assert sent[1]["data"]["content"]["text"] == "[redacted: operator-memory opt-out]"


def test_a_bus_that_is_away_holds_up_nothing_and_gets_the_message_later(sent, monkeypatch):
    release = threading.Event()
    attempts = []

    def publish(event):
        attempts.append(event["id"])
        if len(attempts) == 1:
            release.wait(5.0)
            raise ConnectionRefusedError("no bus")
        sent.append(event)

    monkeypatch.setattr(inbound, "publish", publish)
    inbound.pre_gateway_dispatch(event=message())  # returns while the first attempt still hangs
    assert sent == []
    release.set()
    inbound._publisher.join()

    assert len(sent) == 1
    assert attempts == [sent[0]["id"]] * 2


def test_a_lost_message_and_a_full_queue_are_logged_and_the_next_one_goes_out(sent, monkeypatch, caplog):
    def publish(event):
        if event["data"]["message_id"].endswith(":1"):
            raise RuntimeError("JetStream rejected publish")
        sent.append(event)

    monkeypatch.setattr(inbound, "publish", publish)
    receive(message("private words", message_id="1"), message(message_id="2"))
    assert [event["data"]["message_id"] for event in sent] == ["research:1001:2"]
    assert "messaging.telegram.received not published (RuntimeError)" in caplog.text
    assert "private words" not in caplog.text

    full = inbound.Publisher(maxsize=1)
    full._queue.put_nowait(inbound._snapshot(message()))
    monkeypatch.setattr(inbound, "_publisher", full)
    inbound.pre_gateway_dispatch(event=message(message_id="3"))
    assert "1 messages already wait for the bus" in caplog.text


def test_nothing_about_an_event_can_raise_into_hermes(sent, monkeypatch):
    assert inbound.pre_gateway_dispatch() is None
    assert inbound.pre_gateway_dispatch(event=object()) is None
    monkeypatch.setenv("BLOODBANK_ENABLED", "false")
    receive(message())
    assert sent == []
