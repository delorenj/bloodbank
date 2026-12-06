"""DW-57 / AD-9: a lane that starts a turn refuses a command older than its staleness bound.

The bound is judged on the envelope ``time`` (docs/command-staleness.md). An expired command
is never dispatched: its journal row is rejected with ``command_expired``, the queued (and any
started) fact is closed by an ``invocation.failed``, and the message is terminally acked. A
redelivery replays the same closure. The cancel lane is exempt (it starts nothing).
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from datetime import datetime, timezone

import pytest

from bloodbank_hermes_gateway.adapter import (
    COMMAND_EXPIRED_MESSAGE,
    COMMAND_EXPIRED_STARTED_MESSAGE,
    COMMAND_EXPIRED_REASON,
    DEFAULT_COMMAND_MAX_AGE_SECONDS,
    BloodbankAdapter,
    command_age_seconds,
)
from bloodbank_hermes_gateway.contract import Invocation, queued_event, started_events
from bloodbank_hermes_gateway.execution_state import envelope_digest
from test_adapter import (
    FakeJetStream,
    FakeMessage,
    as_interactive,
    lane,
    make_adapter,
    make_lane_adapter,
    write_registry,
)

QUEUED = "bloodbank.agent.invocation.queued"
STARTED = "bloodbank.agent.invocation.started"
FAILED = "bloodbank.agent.invocation.failed"
TURN_STARTED = "bloodbank.conversation.turn.started"
TURN_COMPLETED = "bloodbank.conversation.turn.completed"
DAY = 86_400.0


def stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def aged(command: dict, seconds: float) -> dict:
    twin = json.loads(json.dumps(command))
    twin["time"] = stamp(time.time() - seconds)
    return twin


def validate(envelope, repo_root):
    hooks = str(repo_root / "services" / "agent-hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    from core.validate import validate_envelope

    validate_envelope(envelope)


def counting_handler(adapter):
    calls = []

    async def handler(event):
        calls.append(event.message_id)
        return "done"

    adapter.set_message_handler(handler)
    return calls


def test_every_turn_lane_has_the_24h_bound_and_cancel_is_exempt(tmp_path):
    adapter = make_lane_adapter(tmp_path)
    extra = adapter.config.extra
    extra["cancel"] = {"enabled": True}
    extra["feedback"] = {"enabled": True, "ack_wait_seconds": 10, "ack_progress_seconds": 1}
    adapter = BloodbankAdapter(adapter.config)
    bounds = {item.name: item.command_max_age for item in adapter.lanes}
    assert DEFAULT_COMMAND_MAX_AGE_SECONDS == DAY
    assert bounds == {"batch": DAY, "interactive": DAY, "cancel": None, "feedback": DAY}


def test_the_bound_is_configurable_per_lane_and_range_checked(tmp_path):
    adapter = make_lane_adapter(tmp_path)
    extra = adapter.config.extra
    extra["command_max_age_seconds"] = 3600
    extra["interactive"]["command_max_age_seconds"] = 600
    configured = BloodbankAdapter(adapter.config)
    assert lane(configured, "batch").command_max_age == 3600
    assert lane(configured, "interactive").command_max_age == 600

    extra["command_max_age_seconds"] = 0  # no off switch: a turn lane always has a bound
    with pytest.raises(ValueError, match="command_max_age_seconds"):
        BloodbankAdapter(adapter.config)
    extra["command_max_age_seconds"] = 3600
    extra["interactive"]["command_max_age_seconds"] = 31 * DAY
    with pytest.raises(ValueError, match="interactive.command_max_age_seconds"):
        BloodbankAdapter(adapter.config)


def test_command_age_reads_the_envelope_time():
    now = 1_800_000_000.0
    assert command_age_seconds({"time": stamp(now - 90)}, now) == pytest.approx(90)
    # An offset time is the same instant as its UTC form.
    offset = datetime.fromtimestamp(now - 90, timezone.utc).astimezone().isoformat()
    assert command_age_seconds({"time": offset}, now) == pytest.approx(90)
    # A future-dated command (producer clock ahead) is not stale.
    assert command_age_seconds({"time": stamp(now + 30)}, now) == pytest.approx(-30)


@pytest.mark.asyncio
async def test_an_expired_batch_command_is_closed_not_run(tmp_path, valid_command, repo_root):
    write_registry(tmp_path)
    adapter = make_adapter(tmp_path, target_profiles={})
    calls = counting_handler(adapter)
    command = aged(valid_command, DAY + 3600)
    message = FakeMessage(command)
    await adapter._handle_broker_message(message)

    assert calls == []
    assert (message.termed, message.acked, message.nacked) == (1, 0, 0)
    assert [event["type"] for event in adapter._js.events] == [QUEUED, FAILED]
    queued, failed = adapter._js.events
    assert failed["data"]["error_code"] == "rejected_pre_start"
    assert failed["data"]["rejection_reason"] == COMMAND_EXPIRED_REASON
    assert failed["data"]["error_message"] == COMMAND_EXPIRED_MESSAGE
    assert failed["causationid"] == queued["id"]
    for event in adapter._js.events:
        validate(event, repo_root)
    row = adapter.execution_state.get(command["command_id"])
    assert row.state == "rejected_pre_start"
    assert row.rejection_reason == COMMAND_EXPIRED_REASON

    # A redelivery (or a restarted gateway) replays the same closure, byte for byte.
    restarted = make_adapter(tmp_path, target_profiles={})
    again_calls = counting_handler(restarted)
    again = FakeMessage(command)
    await restarted._handle_broker_message(again)
    assert again_calls == [] and again.termed == 1
    assert restarted._js.events == adapter._js.events


@pytest.mark.asyncio
async def test_a_command_inside_the_bound_runs(tmp_path, valid_command):
    write_registry(tmp_path)
    adapter = make_adapter(tmp_path, target_profiles={})
    calls = counting_handler(adapter)
    command = aged(valid_command, DAY - 3600)
    message = FakeMessage(command)
    await adapter._handle_broker_message(message)
    assert calls == [command["command_id"]]
    assert message.acked == 1 and message.termed == 0
    assert FAILED not in [event["type"] for event in adapter._js.events]


@pytest.mark.asyncio
async def test_a_started_row_redelivered_past_the_bound_is_closed_not_rerun(
    tmp_path, valid_command, repo_root
):
    write_registry(tmp_path)
    adapter = make_adapter(tmp_path, target_profiles={})
    command = aged(valid_command, DAY + 60)
    invocation = Invocation.from_envelope(command, "bloodbank-pm", "batch")
    digest = envelope_digest(command)
    # An earlier process started the turn, then died before it finished.
    adapter.execution_state.claim_pending(
        command_id=command["command_id"],
        digest=digest,
        profile="bloodbank-pm",
        queued_events=(queued_event(invocation),),
        lane="batch",
    )
    adapter.execution_state.mark_started(
        command_id=command["command_id"],
        digest=digest,
        started_events=started_events(invocation),
    )
    calls = counting_handler(adapter)
    message = FakeMessage(command)
    await adapter._handle_broker_message(message)

    assert calls == [] and message.termed == 1
    row = adapter.execution_state.get(command["command_id"])
    assert row.state == "rejected_closed"
    assert row.rejection_reason == COMMAND_EXPIRED_REASON
    failed, turn = row.terminal_events
    assert (failed["type"], turn["type"]) == (FAILED, TURN_COMPLETED)
    assert failed["data"]["error_code"] == COMMAND_EXPIRED_REASON
    assert failed["data"]["error_message"] == COMMAND_EXPIRED_STARTED_MESSAGE
    assert "no Hermes turn ran" not in failed["data"]["error_message"]
    assert tuple(adapter._js.events[-2:]) == row.terminal_events
    for event in row.terminal_events:
        validate(event, repo_root)


@pytest.mark.asyncio
async def test_a_command_that_expires_while_it_waits_for_a_slot_is_not_dispatched(
    tmp_path, valid_command
):
    write_registry(tmp_path)
    adapter = make_adapter(tmp_path, target_profiles={})
    calls = counting_handler(adapter)
    command = aged(valid_command, DAY - 5)
    readings = []

    def clock():
        # The first reading is at fetch (inside the bound); every later one is at
        # admission, after a long wait behind a same-thread predecessor.
        readings.append(None)
        return time.time() + (0 if len(readings) == 1 else 3600)

    adapter._wall_clock = clock
    message = FakeMessage(command)
    await adapter._handle_broker_message(message)
    assert len(readings) == 2
    assert calls == [] and message.termed == 1
    row = adapter.execution_state.get(command["command_id"])
    assert row.state == "rejected_pre_start"
    assert row.rejection_reason == COMMAND_EXPIRED_REASON


@pytest.mark.asyncio
async def test_the_interactive_lane_refuses_an_expired_invoke(tmp_path, valid_command):
    write_registry(tmp_path)
    adapter = make_lane_adapter(tmp_path)
    calls = counting_handler(adapter)
    command = aged(as_interactive(valid_command), DAY + 1)
    message = FakeMessage(command)
    await adapter._handle_broker_message(message, lane(adapter, "interactive"))
    assert calls == [] and message.termed == 1
    failed = adapter._js.events[-1]
    assert failed["type"] == FAILED
    assert failed["data"]["rejection_reason"] == COMMAND_EXPIRED_REASON
    assert failed["data"]["lane"] == "interactive"


@pytest.mark.asyncio
async def test_a_stale_cancel_is_still_answered(tmp_path, valid_command):
    """The cancel lane is exempt: a week-old cancel is handled, never expired."""

    from test_cancel import REJECTED, cancel_for, command_on, events, make_cancel_adapter, send_cancel

    adapter = make_cancel_adapter(tmp_path)
    target = command_on(valid_command, "batch")  # never sent
    cancel = cancel_for(target, command_id=str(uuid.uuid4()))
    cancel["time"] = stamp(time.time() - 7 * DAY)
    message = await send_cancel(adapter, cancel)
    assert message.acked == 1
    [rejected] = events(adapter, REJECTED)
    assert rejected["data"]["reason"] == "unknown_invocation"


@pytest.mark.asyncio
async def test_the_feedback_lane_refuses_an_expired_submission(tmp_path, monkeypatch, repo_root):
    from test_review_feedback import adapter as feedback_adapter, frozen
    from core.review_feedback import build_command, feedback_digest

    row = frozen()
    row["createdAt"] = stamp(time.time() - DAY - 60)
    row["digest"] = feedback_digest(row)
    command = build_command(row)
    gateway = feedback_adapter(tmp_path, monkeypatch)
    calls = counting_handler(gateway)
    message = FakeMessage(command)
    await gateway._handle_broker_message(message, gateway.lanes[-1])

    assert calls == [] and message.termed == 1
    journal = gateway.execution_state.get(command["command_id"])
    assert journal.state == "rejected_pre_start"
    assert journal.rejection_reason == COMMAND_EXPIRED_REASON
    failed = [event for event in gateway._js.events if event["type"] == FAILED]
    assert [event["data"]["rejection_reason"] for event in failed] == [COMMAND_EXPIRED_REASON]
    assert failed[0]["data"]["error_code"] == "rejected_pre_start"
    for event in gateway._js.events:
        validate(event, repo_root)
