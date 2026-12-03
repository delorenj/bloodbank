"""BB-77: bloodbank.agent.invocation.cancel, the operator stop for a running turn."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import uuid
from types import SimpleNamespace

import pytest

from bloodbank_hermes_gateway.adapter import BloodbankAdapter
from bloodbank_hermes_gateway.contract import (
    CANCEL,
    CommandInvalid,
    cancel_command_id,
    cancel_rejected_event,
    decode_command,
)
from test_adapter import (
    FakeJetStream,
    JsMessage,
    lane,
    make_adapter,
    make_lane_adapter,
    stopping_runner,
    write_registry,
)

FAILED = "bloodbank.agent.invocation.failed"
COMPLETED = "bloodbank.agent.invocation.completed"
TURN_COMPLETED = "bloodbank.conversation.turn.completed"
REJECTED = "bloodbank.agent.invocation.cancel_rejected"


def validate(envelope, repo_root):
    hooks = str(repo_root / "services" / "agent-hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    from core.validate import validate_envelope

    validate_envelope(envelope)


def make_cancel_adapter(tmp_path, *, interactive=None, batch=None):
    base = make_lane_adapter(tmp_path)
    extra = base.config.extra
    extra["cancel"] = {"enabled": True}
    extra["interactive"].update(interactive or {})
    extra.update(batch or {})
    adapter = BloodbankAdapter(base.config)
    adapter._js = FakeJetStream()
    for item in adapter.lanes:
        item.ack_progress = 0.01
    return adapter


def command_on(valid_command, lane_name, *, thread="thread-1"):
    command = json.loads(json.dumps(valid_command))
    command["command_id"] = str(uuid.uuid4())
    command["correlationid"] = str(uuid.uuid4())
    command["data"]["thread_id"] = thread
    if lane_name == "interactive":
        command["type"] = "bloodbank.agent.invocation.invoke"
        command["dataschema"] = "apicurio://holyfields/bloodbank.agent.invocation.invoke/versions/1"
        command["schemaref"] = "bloodbank.agent.invocation.invoke.v1"
    return command


def cancel_for(target, *, by="invocation", agent=None, command_id=None, reason="operator pressed stop"):
    data = {"target_agent_id": agent or target["data"]["target_agent_id"], "reason": reason}
    if by in {"invocation", "both"}:
        data["invocation_id"] = target["command_id"]
    if by in {"correlation", "both"}:
        data["target_correlationid"] = target["correlationid"]
    command_id = command_id or cancel_command_id(target["command_id"])
    return {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "source": "urn:33god:service:holocene",
        "type": "bloodbank.agent.invocation.cancel",
        "subject": "bloodbank.cmd.agent.invocation.cancel",
        "time": "2026-12-03T12:00:00Z",
        "datacontenttype": "application/json",
        "dataschema": "apicurio://holyfields/bloodbank.agent.invocation.cancel/versions/1",
        "correlationid": str(uuid.uuid4()),
        "causationid": None,
        "producer": "holocene",
        "service": "holocene",
        "domain": "agent",
        "schemaref": "bloodbank.agent.invocation.cancel.v1",
        "kind": "command",
        "actor": {"type": "operator", "agent_id": "operator:test"},
        "command_id": command_id,
        "idempotency_key": f"agent.invocation.cancel:{command_id}",
        "delivery": "single_consumer",
        "data": data,
    }


async def start_turn(adapter, command, lane_name):
    running = asyncio.Event()
    release = asyncio.Event()
    cancelled = asyncio.Event()
    calls = []

    async def handler(event):
        calls.append(event.message_id)
        running.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "The answer."

    adapter.set_message_handler(handler)
    message = JsMessage(command)
    task = asyncio.create_task(
        adapter._handle_broker_message(message, lane(adapter, lane_name))
    )
    await asyncio.wait_for(running.wait(), 2)
    return SimpleNamespace(
        message=message, task=task, release=release, cancelled=cancelled, calls=calls
    )


async def send_cancel(adapter, envelope):
    message = JsMessage(envelope)
    await asyncio.wait_for(
        adapter._handle_broker_message(message, lane(adapter, "cancel")), 5
    )
    return message


def events(adapter, event_type, command_id=None):
    return [
        event
        for event in adapter._js.events
        if event["type"] == event_type
        and (command_id is None or event["data"].get("command_id") == command_id)
    ]


def types_for(adapter, command):
    return [
        event["type"]
        for event in adapter._js.events
        if event["data"].get("command_id") == command["command_id"]
    ]


def assert_cancelled(adapter, command, cancel, *, dispatched=True, stopped=True):
    [failed] = events(adapter, FAILED, command["command_id"])
    data = failed["data"]
    assert data["error_code"] == "cancelled_by_operator"
    assert data["cancel_command_id"] == cancel["command_id"]
    assert data["cancel_reason"] == cancel["data"]["reason"]
    assert data["cancelled_by"] == cancel["actor"]
    assert data["dispatched"] is dispatched
    assert data["turn_stopped"] is stopped
    assert "by an operator cancel" in data["error_message"]
    [turn] = [
        event
        for event in events(adapter, TURN_COMPLETED)
        if event["causationid"] == failed["id"]
    ]
    assert turn["data"]["outcome"] == "canceled"
    assert events(adapter, COMPLETED, command["command_id"]) == []
    row = adapter.execution_state.get(command["command_id"])
    assert (row.state, row.outcome, row.failure_code) == (
        "completed",
        "cancelled",
        "cancelled_by_operator",
    )
    return failed


# -- configuration and contract ---------------------------------------------


def test_cancel_lane_is_on_by_default_and_strict(tmp_path):
    adapter = make_adapter(tmp_path)
    extra = adapter.config.extra
    del extra["cancel"]
    built = BloodbankAdapter(adapter.config)
    cancel = lane(built, "cancel")
    assert cancel.spec == CANCEL
    assert cancel.durable == "bloodbank-hermes-gateway-cancel"
    assert cancel.spec.subject == "bloodbank.cmd.agent.invocation.cancel"
    assert (cancel.max_inflight, cancel.max_deliver, cancel.turn_timeout) == (4, 5, None)
    assert cancel.queued_capacity == 0 and cancel.max_ack_pending == 4

    extra["cancel"] = {"enabled": False}
    assert [item.name for item in BloodbankAdapter(adapter.config).lanes] == ["batch"]
    extra["cancel"] = {"max_inflight": 2, "durable_name": "ops-cancel"}
    tuned = lane(BloodbankAdapter(adapter.config), "cancel")
    assert (tuned.max_inflight, tuned.durable) == (2, "ops-cancel")

    for bad in ({"enabled": "yes"}, {"max_inflight": 0}, {"durable_name": " "}, "on"):
        extra["cancel"] = bad
        with pytest.raises(ValueError, match="cancel"):
            BloodbankAdapter(adapter.config)
    extra["cancel"] = {"durable_name": "bloodbank-hermes-gateway"}
    with pytest.raises(ValueError, match="unique"):
        BloodbankAdapter(adapter.config)


def test_cancel_command_decodes_strictly_and_matches_its_schema(valid_command, repo_root):
    cancel = cancel_for(valid_command)
    decoded = decode_command(json.dumps(cancel).encode(), lane=CANCEL)
    assert decoded["data"]["invocation_id"] == valid_command["command_id"]
    validate(cancel, repo_root)
    by_correlation = cancel_for(valid_command, by="correlation")
    decode_command(json.dumps(by_correlation).encode(), lane=CANCEL)
    validate(by_correlation, repo_root)

    # The convention: one deterministic command_id per target invocation.
    assert cancel["command_id"] == cancel_command_id(valid_command["command_id"])
    assert cancel_command_id(valid_command["command_id"]) == str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"bloodbank:agent.invocation.cancel:{valid_command['command_id']}",
        )
    )

    def broken(**changes):
        envelope = json.loads(json.dumps(cancel))
        for key, value in changes.items():
            if value is None:
                envelope["data"].pop(key, None)
            else:
                envelope["data"][key] = value
        return json.dumps(envelope).encode()

    with pytest.raises(CommandInvalid, match="invocation_id or data.target_correlationid"):
        decode_command(broken(invocation_id=None), lane=CANCEL)
    with pytest.raises(CommandInvalid, match="UUID"):
        decode_command(broken(invocation_id="not-a-uuid"), lane=CANCEL)
    with pytest.raises(CommandInvalid, match="reason"):
        decode_command(broken(reason="x" * 201), lane=CANCEL)
    with pytest.raises(CommandInvalid, match="target_agent_id"):
        decode_command(broken(target_agent_id=" "), lane=CANCEL)
    # A cancel needs no prompt, and an invocation command is not a cancel.
    with pytest.raises(CommandInvalid, match="type"):
        decode_command(json.dumps(valid_command).encode(), lane=CANCEL)
    with pytest.raises(CommandInvalid, match="type"):
        decode_command(json.dumps(cancel).encode())

    from core.validate import EnvelopeInvalid

    no_handle = json.loads(json.dumps(cancel))
    del no_handle["data"]["invocation_id"]
    with pytest.raises(EnvelopeInvalid):
        validate(no_handle, repo_root)

    rejected = cancel_rejected_event(cancel, reason="unknown_invocation", detail="nothing")
    validate(rejected, repo_root)
    assert rejected["subject"] == "bloodbank.evt.agent.invocation.cancel_rejected"
    assert rejected["causationid"] == cancel["id"]
    assert rejected["correlationid"] == cancel["correlationid"]
    assert rejected["id"] == cancel_rejected_event(cancel, reason="unknown_invocation", detail="x")["id"]
    with pytest.raises(ValueError):
        cancel_rejected_event(cancel, reason="nope", detail="x")


# -- stopping a running turn --------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("lane_name", ["interactive", "batch"])
async def test_cancel_stops_a_running_turn_through_the_stop_path(
    tmp_path, valid_command, repo_root, lane_name
):
    adapter = make_cancel_adapter(tmp_path)
    command = command_on(valid_command, lane_name)
    turn = await start_turn(adapter, command, lane_name)

    cancel = cancel_for(command)
    cancel_message = await send_cancel(adapter, cancel)
    await asyncio.wait_for(turn.task, 2)

    # Hermes' own /stop, under the operator message id, really ended the turn.
    assert turn.cancelled.is_set()
    assert [(e.text, e.message_id) for e in adapter.stop_events] == [
        ("/stop", f"{command['command_id']}:operator-cancel-stop")
    ]
    assert adapter._active_sessions == {}
    assert (turn.message.acked, turn.message.nacked, turn.message.termed) == (1, 0, 0)
    assert (cancel_message.acked, cancel_message.nacked, cancel_message.termed) == (1, 0, 0)
    assert types_for(adapter, command) == [
        "bloodbank.agent.invocation.queued",
        "bloodbank.conversation.turn.started",
        "bloodbank.agent.invocation.started",
        FAILED,
        TURN_COMPLETED,
    ]
    failed = assert_cancelled(adapter, command, cancel)
    assert failed["data"]["lane"] == lane_name
    validate(failed, repo_root)
    assert events(adapter, REJECTED) == []
    stored = adapter.execution_state.get_cancel(cancel["command_id"])
    assert (stored.outcome, stored.invocation_id) == ("stopped", command["command_id"])
    assert command["command_id"] not in adapter._records
    assert adapter._conversation_locks == {}


@pytest.mark.asyncio
async def test_cancel_by_correlation_finds_the_running_turn(tmp_path, valid_command):
    adapter = make_cancel_adapter(tmp_path)
    command = command_on(valid_command, "interactive")
    turn = await start_turn(adapter, command, "interactive")
    cancel = cancel_for(command, by="correlation", command_id=str(uuid.uuid4()))
    await send_cancel(adapter, cancel)
    await asyncio.wait_for(turn.task, 2)
    assert_cancelled(adapter, command, cancel)


@pytest.mark.asyncio
async def test_cancel_stops_a_detached_turn(tmp_path, valid_command):
    adapter = make_cancel_adapter(
        tmp_path,
        interactive={
            "detach_on_timeout": True,
            "max_detached": 2,
            "turn_timeout_seconds": 0.1,
            "detached_ceiling_seconds": 5.0,
        },
    )
    interactive = lane(adapter, "interactive")
    command = command_on(valid_command, "interactive")
    turn = await start_turn(adapter, command, "interactive")
    for _ in range(200):
        if events(adapter, "bloodbank.agent.invocation.detached", command["command_id"]):
            break
        await asyncio.sleep(0.01)
    assert turn.task in interactive.detached
    assert adapter.stop_events == []

    cancel = cancel_for(command)
    await send_cancel(adapter, cancel)
    await asyncio.wait_for(turn.task, 2)

    assert turn.cancelled.is_set()
    failed = assert_cancelled(adapter, command, cancel)
    assert failed["data"]["detached"] is True
    assert failed["data"]["detached_after_seconds"] >= 0.1
    assert turn.message.acked == 1
    assert interactive.detached == set()


# -- idempotency and typed rejections -----------------------------------------


@pytest.mark.asyncio
async def test_a_second_cancel_with_the_same_command_id_is_one_stop(tmp_path, valid_command):
    adapter = make_cancel_adapter(tmp_path)
    command = command_on(valid_command, "interactive")
    turn = await start_turn(adapter, command, "interactive")

    first = cancel_for(command)
    await send_cancel(adapter, first)
    await asyncio.wait_for(turn.task, 2)
    published = len(adapter._js.events)

    # A double click: a new envelope (id, time) with the same command_id.
    second = cancel_for(command)
    assert second["id"] != first["id"] and second["command_id"] == first["command_id"]
    message = await send_cancel(adapter, second)

    assert (message.acked, message.nacked, message.termed) == (1, 0, 0)
    assert len(adapter.stop_events) == 1
    assert len(adapter._js.events) == published  # nothing published twice
    assert len(events(adapter, FAILED, command["command_id"])) == 1

    # Reusing that command_id for a different target is poison, not a dedupe.
    other = cancel_for(command, command_id=first["command_id"], by="correlation")
    poison = await send_cancel(adapter, other)
    assert (poison.acked, poison.termed) == (0, 1)


@pytest.mark.asyncio
async def test_a_concurrent_redelivery_of_the_same_cancel_waits(tmp_path, valid_command):
    adapter = make_cancel_adapter(tmp_path)
    cancel = cancel_for(command_on(valid_command, "batch"))
    adapter._cancel_inflight.add(cancel["command_id"])
    message = await send_cancel(adapter, cancel)
    assert (message.acked, message.nacked, message.nak_delays) == (0, 1, [1.0])
    assert adapter._cancel_inflight == {cancel["command_id"]}
    assert adapter._js.events == []


@pytest.mark.asyncio
async def test_cancel_after_completion_is_rejected_already_terminal(
    tmp_path, valid_command, repo_root
):
    adapter = make_cancel_adapter(tmp_path)
    command = command_on(valid_command, "batch")
    turn = await start_turn(adapter, command, "batch")
    turn.release.set()
    await asyncio.wait_for(turn.task, 2)
    assert len(events(adapter, COMPLETED, command["command_id"])) == 1

    cancel = cancel_for(command)
    message = await send_cancel(adapter, cancel)
    assert (message.acked, message.termed) == (1, 0)
    assert adapter.stop_events == []
    [rejected] = events(adapter, REJECTED)
    validate(rejected, repo_root)
    assert rejected["data"]["reason"] == "already_terminal"
    assert rejected["data"]["invocation_id"] == command["command_id"]
    assert rejected["data"]["cancel_command_id"] == cancel["command_id"]
    assert rejected["causationid"] == cancel["id"]
    assert events(adapter, FAILED, command["command_id"]) == []

    # The answer is journaled once: a repeat publishes nothing new.
    again = await send_cancel(adapter, cancel_for(command))
    assert again.acked == 1 and len(events(adapter, REJECTED)) == 1


@pytest.mark.asyncio
async def test_cancel_of_an_unknown_invocation_is_rejected_not_logged(tmp_path, valid_command):
    adapter = make_cancel_adapter(tmp_path)
    command = command_on(valid_command, "batch")  # never sent
    message = await send_cancel(adapter, cancel_for(command))
    assert message.acked == 1
    [rejected] = events(adapter, REJECTED)
    assert rejected["data"]["reason"] == "unknown_invocation"
    assert rejected["data"]["invocation_id"] == command["command_id"]

    by_correlation = cancel_for(command, by="correlation", command_id=str(uuid.uuid4()))
    await send_cancel(adapter, by_correlation)
    assert [e["data"]["reason"] for e in events(adapter, REJECTED)] == [
        "unknown_invocation",
        "unknown_invocation",
    ]


@pytest.mark.asyncio
async def test_a_retry_after_an_unknown_invocation_rejection_still_stops_the_turn(
    tmp_path, valid_command
):
    adapter = make_cancel_adapter(tmp_path)
    command = command_on(valid_command, "interactive")

    # Stop pressed while the command is still in the broker queue (not live yet).
    first = cancel_for(command)
    await send_cancel(adapter, first)
    [rejected] = events(adapter, REJECTED)
    assert rejected["data"]["reason"] == "unknown_invocation"

    # The command is then fetched and starts running.
    turn = await start_turn(adapter, command, "interactive")

    # The operator presses Stop again: same conventional command_id, new envelope.
    retry = cancel_for(command)
    assert retry["command_id"] == first["command_id"] and retry["id"] != first["id"]
    message = await send_cancel(adapter, retry)
    await asyncio.wait_for(turn.task, 2)

    assert (message.acked, message.termed) == (1, 0)
    assert len(adapter.stop_events) == 1
    assert_cancelled(adapter, command, retry)
    assert len(events(adapter, REJECTED)) == 1

    # A redelivery of the very same rejected envelope is still one answer.
    adapter2 = make_cancel_adapter(tmp_path / "b")
    await send_cancel(adapter2, first)
    await send_cancel(adapter2, first)
    ids = [e["id"] for e in events(adapter2, REJECTED)]
    assert len(ids) == 2 and len(set(ids)) == 1  # same Nats-Msg-Id: broker dedupes


@pytest.mark.asyncio
async def test_cancel_for_the_wrong_target_is_rejected_unknown_target(tmp_path, valid_command):
    adapter = make_cancel_adapter(tmp_path)
    write_registry(tmp_path)
    command = command_on(valid_command, "interactive")
    turn = await start_turn(adapter, command, "interactive")

    wrong = cancel_for(command, agent="research")
    message = await send_cancel(adapter, wrong)
    assert message.acked == 1
    [rejected] = events(adapter, REJECTED)
    assert rejected["data"]["reason"] == "unknown_target"
    # The turn was not touched and still finishes normally.
    assert adapter.stop_events == [] and not adapter._records[command["command_id"]].finalizing
    turn.release.set()
    await asyncio.wait_for(turn.task, 2)
    assert len(events(adapter, COMPLETED, command["command_id"])) == 1

    # Nothing running and a target that resolves to no profile: unknown_target too.
    nobody = cancel_for(command_on(valid_command, "batch"), agent="nobody")
    await send_cancel(adapter, nobody)
    assert events(adapter, REJECTED)[-1]["data"]["reason"] == "unknown_target"


@pytest.mark.asyncio
async def test_poison_cancel_is_terminated(tmp_path, valid_command):
    adapter = make_cancel_adapter(tmp_path)
    cancel = cancel_for(valid_command)
    del cancel["data"]["invocation_id"]
    message = await send_cancel(adapter, cancel)
    assert (message.acked, message.termed) == (0, 1)
    assert adapter._js.events == []


# -- the finalizer claim ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_completion_that_claims_first_wins_and_the_cancel_is_rejected(
    tmp_path, valid_command
):
    adapter = make_cancel_adapter(tmp_path)
    command = command_on(valid_command, "batch")
    turn = await start_turn(adapter, command, "batch")

    # Hold the completion inside its journal write: it owns the claim already.
    entered = threading.Event()
    gate = threading.Event()
    original = adapter.execution_state.mark_completed

    def slow_mark_completed(**kwargs):
        entered.set()
        gate.wait(5)
        return original(**kwargs)

    adapter.execution_state.mark_completed = slow_mark_completed
    turn.release.set()
    await asyncio.to_thread(entered.wait, 2)
    assert adapter._records[command["command_id"]].finalizing

    await send_cancel(adapter, cancel_for(command))
    gate.set()
    await asyncio.wait_for(turn.task, 2)

    assert adapter.stop_events == []
    assert [e["data"]["reason"] for e in events(adapter, REJECTED)] == ["already_terminal"]
    assert len(events(adapter, COMPLETED, command["command_id"])) == 1
    assert events(adapter, FAILED, command["command_id"]) == []


@pytest.mark.asyncio
async def test_a_completion_after_the_cancel_claimed_cannot_flip_the_outcome(
    tmp_path, valid_command
):
    adapter = make_cancel_adapter(tmp_path)
    adapter.stop_ineffective = True  # the turn ignores the stop and finishes anyway
    command = command_on(valid_command, "batch")
    turn = await start_turn(adapter, command, "batch")

    cancel = cancel_for(command)
    await send_cancel(adapter, cancel)
    turn.release.set()  # the real answer arrives after the cancel's claim
    await asyncio.wait_for(turn.task, 2)
    for _ in range(50):
        if not adapter._active_sessions:
            break
        await asyncio.sleep(0.01)

    assert_cancelled(adapter, command, cancel, stopped=False)
    assert "did not confirm" in events(adapter, FAILED, command["command_id"])[0]["data"]["error_message"]
    assert types_for(adapter, command).count(TURN_COMPLETED) == 1
    assert turn.message.acked == 1


@pytest.mark.asyncio
async def test_the_wall_clock_firing_during_the_stop_stands_down(tmp_path, valid_command):
    adapter = make_cancel_adapter(tmp_path, interactive={"turn_timeout_seconds": 0.2})
    command = command_on(valid_command, "interactive")
    turn = await start_turn(adapter, command, "interactive")
    original = adapter._stop_turn

    async def slow_stop(record, **kwargs):
        await asyncio.sleep(0.4)  # the lane limit expires meanwhile
        return await original(record, **kwargs)

    adapter._stop_turn = slow_stop
    cancel = cancel_for(command)
    await send_cancel(adapter, cancel)
    await asyncio.wait_for(turn.task, 2)

    assert_cancelled(adapter, command, cancel)  # not turn_timeout
    assert len(adapter.stop_events) == 1


@pytest.mark.asyncio
async def test_a_shutdown_interrupt_cannot_override_the_operator_code(tmp_path, valid_command):
    adapter = make_cancel_adapter(tmp_path)
    runner = stopping_runner(adapter)
    command = command_on(valid_command, "interactive")
    turn = await start_turn(adapter, command, "interactive")
    record = adapter._records[command["command_id"]]
    runner.begin_stop()
    runner._running_agents = {adapter._session_key(record.event): object()}
    adapter._note_shutdown_interrupt(runner)
    assert record.shutdown_interrupt == "restart"

    cancel = cancel_for(command)
    await send_cancel(adapter, cancel)
    await asyncio.wait_for(turn.task, 2)

    assert_cancelled(adapter, command, cancel)  # not interrupted_by_shutdown / processing_cancelled
    assert turn.message.nacked == 0 and turn.message.acked == 1


@pytest.mark.asyncio
async def test_the_cancel_lane_keeps_fetching_while_hermes_drains(tmp_path):
    adapter = make_cancel_adapter(tmp_path)
    runner = stopping_runner(adapter)
    runner.begin_stop()
    fetched = []

    class Subscription:
        async def fetch(self, capacity, **_kwargs):
            fetched.append(capacity)
            return []

    cancel_lane = lane(adapter, "cancel")
    cancel_lane.subscription = Subscription()
    lane(adapter, "batch").subscription = Subscription()
    await adapter._consume_once(cancel_lane)
    await adapter._consume_once(lane(adapter, "batch"))
    assert fetched == [4]  # the cancel lane fetched; the batch lane paused


# -- a command that never reached Hermes --------------------------------------


@pytest.mark.asyncio
async def test_cancel_of_a_command_waiting_for_its_thread_closes_it_unrun(
    tmp_path, valid_command, repo_root
):
    adapter = make_cancel_adapter(tmp_path)
    first = command_on(valid_command, "batch", thread="hot")
    turn = await start_turn(adapter, first, "batch")
    second = command_on(valid_command, "batch", thread="hot")
    waiting = JsMessage(second)
    waiting_task = asyncio.create_task(
        adapter._handle_broker_message(waiting, lane(adapter, "batch"))
    )
    for _ in range(100):
        if second["command_id"] in adapter._records:
            break
        await asyncio.sleep(0.01)
    assert adapter._records[second["command_id"]].admitted is False

    cancel = cancel_for(second)
    await send_cancel(adapter, cancel)
    # Closed at once, while its predecessor still holds the thread.
    failed = assert_cancelled(adapter, second, cancel, dispatched=False)
    validate(failed, repo_root)
    assert adapter.stop_events == [] and not waiting_task.done()

    turn.release.set()
    await asyncio.wait_for(asyncio.gather(turn.task, waiting_task), 2)
    assert turn.calls == [first["command_id"]]  # the cancelled prompt never ran
    assert (waiting.acked, waiting.nacked) == (1, 0)
    assert len(events(adapter, FAILED, second["command_id"])) == 1
    assert len(events(adapter, COMPLETED, first["command_id"])) == 1
