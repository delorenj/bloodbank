"""A hub restart neither loses nor doubles a queued publication (DW-55 open item 1).

Before: the shutdown drain gave accepted work two seconds, then cancelled it; a publisher still queued
behind the per-session lock and the two publish slots (p99 ~45 s under load) was recorded
`interrupted`/`unknown` and never ran, so its hook never reached Bloodbank. redeploy-landed now restarts
hook-hub on every landing that touches it, which made that loss routine.

Now: when the grace ends, every publisher still queued or running is written to the publish spool before
anything is cancelled, its receipt stays pending (`spooled`), and the next hub replays each one once, in
order. A publisher that was already running may have reached the broker; its replay carries the same
envelope id (publish_event_id, given as BB_HOOK_EVENT_ID), and Candystore keeps one row per id.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

import pytest

from test_hub import HUB_DIR

sys.path.insert(0, str(HUB_DIR))
from publish_spool import PublishSpool, publish_event_id  # noqa: E402
from receipts import ReceiptStore, now_iso  # noqa: E402

# Records "<event id> <tool_use_id> <state>" at once (the broker saw the PUB), then waits for the gate
# file before it reports success (the PONG). Killed while waiting = sent, but never acknowledged.
PUBLISHER = """import json, os, sys, time
from pathlib import Path
payload = json.load(sys.stdin)
event_id = os.environ.get("BB_HOOK_EVENT_ID", "MISSING")
with open(sys.argv[1], "a") as fh:
    fh.write(f"{event_id} {payload['tool_use_id']}\\n")
gate = Path(sys.argv[2])
while not gate.exists():
    time.sleep(0.02)
print(json.dumps({"status": "succeeded", "event_id": event_id,
                  "event_type": "bloodbank.agent.tool.completed", "publish_status": "sent"}))
"""

SLOW = """import sys, time
time.sleep(30)
"""


@pytest.fixture
def hub_module(tmp_path, monkeypatch):
    import hub
    (tmp_path / "overlay").mkdir()
    monkeypatch.setattr(hub, "RECEIPT_PATH", tmp_path / "receipts.sqlite3")
    monkeypatch.setattr(hub, "LOG_PATH", tmp_path / "hub.log")
    monkeypatch.setattr(hub, "FAILURE_PATH", tmp_path / "request-failures.jsonl")
    monkeypatch.setattr(hub, "OVERLAY_DIR", tmp_path / "overlay")
    monkeypatch.setattr(hub, "OBSERVATION_DEBOUNCE", 0.0)
    monkeypatch.setattr(hub, "REGISTRY", tmp_path / "handlers.toml")
    monkeypatch.setattr(hub, "PUBLISH_SPOOL", "")
    monkeypatch.setattr(hub, "PUBLISH_SLOTS", 1)
    monkeypatch.setattr(hub, "SHUTDOWN_GRACE", 0.4)
    return hub


def make_server(hub, tmp_path: Path, registry: str = ""):
    hub.REGISTRY.write_text(registry)
    server = hub.Server()
    publisher = tmp_path / "publisher.py"
    publisher.write_text(PUBLISHER)

    def fake_publisher(cli, native, binding):
        if binding is None or not binding.get("event_type"):
            return None
        return hub.Handler({"id": "bloodbank-publisher", "mode": "async", "on_native": [native],
                            "command": [sys.executable, str(publisher), str(tmp_path / "wire.log"),
                                        str(tmp_path / "ack")],
                            "timeout_ms": 20000})

    server.publisher = fake_publisher
    return server


def post_tool(call: str, session: str = "replay-session"):
    return {"v": 1, "cli": "claude", "native": "PostToolUse", "cwd": "/tmp", "env": {},
            "payload": {"session_id": session, "tool_use_id": call, "tool_name": "Write",
                        "tool_input": {"file_path": f"/tmp/{call}"}, "tool_response": {"success": True}}}


async def settle(server, timeout=20.0):
    deadline = time.monotonic() + timeout
    while server.background and time.monotonic() < deadline:
        await asyncio.wait(set(server.background), timeout=max(0.0, deadline - time.monotonic()))


async def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition never held")
        await asyncio.sleep(0.02)


def wire(tmp_path: Path) -> list[tuple[str, str]]:
    path = tmp_path / "wire.log"
    return [tuple(line.split()) for line in path.read_text().splitlines()] if path.exists() else []


def publisher_row(store: ReceiptStore, iid: str) -> dict:
    return next(e for e in store.detail(iid)["executions"] if e["handler_id"] == "bloodbank-publisher")


def test_a_restart_mid_queue_publishes_every_queued_event_exactly_once_by_event_id(hub_module, tmp_path):
    hub = hub_module
    calls = [f"toolu_{n}" for n in range(5)]

    async def first_hub():
        server = make_server(hub, tmp_path)
        replies = [await server.dispatch(post_tool(call)) for call in calls]
        # One slot and one session: the first publisher is running (it already "sent"), four are queued.
        await wait_for(lambda: len(wire(tmp_path)) == 1)
        await server.drain()
        return server, [r["invocation_id"] for r in replies]

    server, iids = asyncio.run(first_hub())
    assert wire(tmp_path) == [(publish_event_id(iids[0]), calls[0])]
    log = (tmp_path / "hub.log").read_text()
    assert "spooled 5 unfinished publishers (1 running, 4 queued)" in log
    assert "interrupted 0 remaining tasks" in log
    for iid in iids:  # owed, not lost: pending in the journal, in the spool on disk
        row = publisher_row(server.store, iid)
        assert (row["status"], row["reason"]) == ("selected", "spooled"), row
        assert server.store.detail(iid)["timeline"][-1]["status"] == "spooled"
    assert len(list((tmp_path / "publish-spool").glob("spool-*.json"))) == 1

    (tmp_path / "ack").write_text("")  # the broker answers from now on

    async def second_hub():
        server = make_server(hub, tmp_path)
        assert server.replay_spooled() == 5
        await settle(server)
        return server

    server = asyncio.run(second_hub())
    sent = wire(tmp_path)
    by_call = defaultdict(set)
    for event_id, call in sent:
        by_call[call].add(event_id)
    # Every queued hook reached the wire, each under ONE event id: the running one twice (sent before
    # the stop, replayed after it), which Candystore stores once; the queued ones exactly once.
    assert {call: ids for call, ids in by_call.items()} == {c: {publish_event_id(i)} for c, i in zip(calls, iids)}
    assert len({event_id for event_id, _ in sent}) == 5
    assert [c for _, c in sent] == [calls[0], *calls]  # arrival order kept within the session
    for iid in iids:
        row = publisher_row(server.store, iid)
        assert (row["status"], row["publish_status"], row["event_id"]) == ("succeeded", "sent", publish_event_id(iid))
        assert server.store.detail(iid)["status"] == "succeeded"
    assert not list((tmp_path / "publish-spool").glob("spool-*.json"))
    assert "replaying 5 spooled publishers from 1 spool file" in (tmp_path / "hub.log").read_text()


def test_a_second_restart_during_replay_spools_only_what_is_still_unfinished(hub_module, tmp_path):
    hub = hub_module
    calls = [f"toolu_twice_{n}" for n in range(3)]

    async def first_hub():
        server = make_server(hub, tmp_path)
        replies = [await server.dispatch(post_tool(call)) for call in calls]
        await wait_for(lambda: len(wire(tmp_path)) == 1)
        await server.drain()
        return [r["invocation_id"] for r in replies]

    iids = asyncio.run(first_hub())

    async def second_hub_stops_again():
        server = make_server(hub, tmp_path)
        server.replay_spooled()
        await wait_for(lambda: len(wire(tmp_path)) == 2)  # the replay of the first is running again
        await server.drain()

    asyncio.run(second_hub_stops_again())
    spools = list((tmp_path / "publish-spool").glob("spool-*.json"))
    assert len(spools) == 1  # the replayed file was taken; one new file holds the three again
    entries = json.loads(spools[0].read_text())["entries"]
    assert [e["invocation_id"] for e in entries] == iids
    assert [e["replays"] for e in entries] == [1, 1, 1]

    (tmp_path / "ack").write_text("")

    async def third_hub():
        server = make_server(hub, tmp_path)
        server.replay_spooled()
        await settle(server)
        return server

    server = asyncio.run(third_hub())
    assert {(e, c) for e, c in wire(tmp_path)} == {(publish_event_id(i), c) for i, c in zip(iids, calls)}
    assert all(publisher_row(server.store, iid)["status"] == "succeeded" for iid in iids)


def test_behavioral_handlers_are_still_interrupted_not_replayed(hub_module, tmp_path):
    hub = hub_module
    slow = tmp_path / "slow.py"
    slow.write_text(SLOW)
    registry = (f'[[handler]]\nid="long-behavior"\nmode="async"\non=["post_tool"]\n'
                f'command=["{sys.executable}","{slow}"]\ntimeout_ms=60000\n')

    async def scenario():
        server = make_server(hub, tmp_path, registry)
        reply = await server.dispatch(post_tool("toolu_behavior"))
        await wait_for(lambda: len(wire(tmp_path)) == 1)
        await server.drain()
        return server, reply["invocation_id"]

    server, iid = asyncio.run(scenario())
    rows = {e["handler_id"]: e for e in server.store.detail(iid)["executions"]}
    assert (rows["long-behavior"]["status"], rows["long-behavior"]["reason"]) == ("interrupted", "shutdown_grace_expired")
    assert rows["bloodbank-publisher"]["status"] == "selected"
    entries = json.loads(next((tmp_path / "publish-spool").glob("spool-*.json")).read_text())["entries"]
    assert [e["handler"]["id"] for e in entries] == ["bloodbank-publisher"]
    assert "interrupted 1 remaining tasks" in (tmp_path / "hub.log").read_text()


def test_a_spool_that_cannot_be_written_falls_back_to_interrupted(hub_module, tmp_path, monkeypatch):
    hub = hub_module

    async def scenario():
        server = make_server(hub, tmp_path)
        def refuse(entries):
            raise OSError(28, "No space left on device")
        server.spool.write = refuse
        reply = await server.dispatch(post_tool("toolu_nospace"))
        await wait_for(lambda: len(wire(tmp_path)) == 1)
        await server.drain()
        return server, reply["invocation_id"]

    server, iid = asyncio.run(scenario())
    row = publisher_row(server.store, iid)
    assert (row["status"], row["reason"], row["publish_status"]) == ("interrupted", "shutdown_grace_expired", "unknown")
    assert "publish spool write failed" in (tmp_path / "hub.log").read_text()


def test_a_spooled_receipt_whose_spool_is_gone_is_failed_spool_lost_on_start(hub_module, tmp_path):
    hub = hub_module

    async def first_hub():
        server = make_server(hub, tmp_path)
        reply = await server.dispatch(post_tool("toolu_lost"))
        await wait_for(lambda: len(wire(tmp_path)) == 1)
        await server.drain()
        return reply["invocation_id"]

    iid = asyncio.run(first_hub())
    for path in (tmp_path / "publish-spool").glob("spool-*.json"):
        path.unlink()
    server = make_server(hub, tmp_path)
    row = publisher_row(server.store, iid)
    assert (row["status"], row["reason"]) == ("failed", "spool_lost")


def test_a_hub_killed_after_the_spool_was_written_still_replays_it(hub_module, tmp_path):
    """systemd's TimeoutStopSec SIGKILL can land after the spool file and before the journal caught up:
    the row is still `started`. The spool on disk is the authority; recover() keeps the row pending."""
    hub = hub_module
    store = ReceiptStore(tmp_path / "receipts.sqlite3")
    iid = "killed-mid-bookkeeping"
    store.claim({"invocation_id": iid, "cli": "claude", "native": "PostToolUse", "role": "post_tool",
                 "event_type": "bloodbank.agent.tool.completed", "session_id": "s", "identity_kind": "tool_call",
                 "received_at": now_iso()})
    store.select(iid, "bloodbank-publisher", "async")
    store.update(iid, "bloodbank-publisher", "started")
    req = {**post_tool("toolu_killed"), "invocation_id": iid, "observed_at": now_iso(), "journaled": True}
    from publish_spool import spool_entry
    PublishSpool(tmp_path / "publish-spool").write([spool_entry(
        req, "post_tool", {"id": "bloodbank-publisher", "mode": "async", "on_native": ["PostToolUse"],
                           "command": ["unused"], "timeout_ms": 1000}, state="started", replays=0)])
    (tmp_path / "ack").write_text("")

    async def scenario():
        server = make_server(hub, tmp_path)
        assert publisher_row(server.store, iid)["status"] == "started"  # not failed by recover()
        server.replay_spooled()
        await settle(server)
        return server

    server = asyncio.run(scenario())
    assert wire(tmp_path) == [(publish_event_id(iid), "toolu_killed")]
    assert publisher_row(server.store, iid)["status"] == "succeeded"


def test_an_unreadable_spool_file_is_quarantined_and_the_rest_replays(tmp_path):
    spool = PublishSpool(tmp_path / "spool")
    good = spool.write([{"v": 1, "invocation_id": "a", "state": "queued", "replays": 0, "role": "post_tool",
                         "handler": {"id": "bloodbank-publisher"}, "request": {"invocation_id": "a"}}])
    (tmp_path / "spool" / "spool-00000000000000000001-1.json").write_text("{torn")
    entries, files, bad = spool.load()
    assert [e["invocation_id"] for e in entries] == ["a"]
    assert files == [good]
    assert bad == ["spool-00000000000000000001-1.json"]
    assert (tmp_path / "spool" / "spool-00000000000000000001-1.json.corrupt").exists()
    assert oct((good.stat().st_mode) & 0o777) == oct(0o600)


def test_the_same_invocation_in_two_spool_files_is_replayed_once(tmp_path):
    spool = PublishSpool(tmp_path / "spool")
    row = {"v": 1, "invocation_id": "dup", "state": "queued", "replays": 0, "role": None,
           "handler": {"id": "bloodbank-publisher"}, "request": {"invocation_id": "dup"}}
    spool.write([row])
    spool.write([row, {**row, "invocation_id": "other"}])
    entries, files, _ = spool.load()
    assert [e["invocation_id"] for e in entries] == ["dup", "other"]
    assert len(files) == 2


def test_only_the_publisher_gets_the_invocation_event_id(hub_module):
    hub = hub_module
    req = {"invocation_id": "iid-1", "env": {"BB_HOOK_EVENT_ID": "client-supplied"}}
    assert hub._child_env(req, "post_tool", "bloodbank-publisher")["BB_HOOK_EVENT_ID"] == publish_event_id("iid-1")
    assert "BB_HOOK_EVENT_ID" not in hub._child_env(req, "post_tool", "skill-lint")
    assert publish_event_id("iid-1") == publish_event_id("iid-1") != publish_event_id("iid-2")
