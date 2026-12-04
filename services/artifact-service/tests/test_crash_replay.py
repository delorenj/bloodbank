"""Crash at every step, restart, redeliver: the same end state every time (AD-11).

A "crash" is a BaseException raised inside a port (nothing in the pipeline may swallow it). A
"restart" is a new Pipeline + Ledger on the same sqlite file, store and bus. After the
redelivery and an outbox drain: storage holds exactly the manifest's objects, exactly one
distinct fact id reached the bus, a terminal reply went out and the outbox has no pending row.
"""
from __future__ import annotations

import pytest

from conftest import Crash, assert_wire_valid, make_command, manifest_keys

FILES = {"index.html": "<p>claim check</p>\n", "assets/style.css": "body{margin:0}\n"}
STALE = "bloodbank/2026-12-04/contract-probe-artifact-create/stale.txt"

# (crash point, after N hits): where in AD-10 the process dies.
POINTS = [
    ("stage", 0),          # materialize, before any byte is written
    ("policy", 0),         # after materialize, before policy answers
    ("put", 0),            # first object not yet written
    ("put", 1),            # mid-write: one object stored, one not
    ("verify", 0),         # all written, nothing verified
    ("verify", 1),         # half verified
    ("list", 0),           # verified, prune not started
    ("delete", 0),         # prune: stale object listed, not yet deleted
    ("hubs", 0),           # pruned, hubs not rewritten
    ("commit.before", 0),  # everything done, transaction not started
    ("reply.before", 0),   # after commit, before the reply
    ("ack", 0),            # after reply, before ack
    ("fact.before", 0),    # after ack, outbox row not yet published
    ("fact.after", 0),     # fact on the bus, outbox row not yet marked
]


@pytest.mark.parametrize("point,after", POINTS, ids=[f"{p}+{a}" for p, a in POINTS])
def test_crash_then_restart_then_redelivery(rig, point, after):
    r = rig(recording=True)
    env = make_command(files=FILES, refs={"index.html"})
    r.stage(FILES, {"index.html"})
    r.store.seed("minio-projects", STALE)
    r.chaos.arm(point, after)

    with pytest.raises(Crash):
        r.deliver(env)
    assert not r.chaos.armed  # it fired

    r.restart()  # new process: memory gone, sqlite + storage + bus remain
    outcome, delivery = r.deliver(env, n=2)
    assert outcome.state == "published" and delivery.acked == 1
    r.pipeline.drain_outbox()

    assert r.store.keys() == manifest_keys(env)  # exactly the manifest, stale object pruned
    assert len(r.bus.facts_by_id) == 1  # one distinct fact id
    assert {msg_id for _, msg_id in r.bus.fact_publishes} == set(r.bus.facts_by_id)
    assert r.ledger.pending_outbox() == []
    last = r.bus.reply_docs()[-1]
    assert last["data"]["state"] == "published"
    assert last["data"]["event_ids"] == list(r.bus.facts_by_id)
    assert r.ledger.final_reply(env["command_id"]) is not None
    assert_wire_valid(r.bus)


def test_a_crash_leaves_no_command_stuck_in_flight(rig):
    """Same process: the in-flight registry and the location lock are released by a crash."""
    r = rig()
    env = make_command()
    r.chaos.arm("put", 0)
    with pytest.raises(Crash):
        r.deliver(env)
    assert r.pipeline._inflight == set() and r.pipeline._location_locks == {}
    outcome, _ = r.deliver(env, n=2)
    assert outcome.state == "published"


def test_crash_after_commit_is_answered_from_the_ledger_not_rerun(rig):
    r = rig()
    env = make_command()
    r.chaos.arm("reply.before", 0)
    with pytest.raises(Crash):
        r.deliver(env)
    puts = r.store.put_count
    r.restart()
    outcome, _ = r.deliver(env, n=2)
    assert outcome.replayed and r.store.put_count == puts  # nothing rewritten


def test_an_unpublished_fact_survives_a_bus_outage_and_goes_out_later(r):
    env = make_command()
    r.bus.fail_fact = ConnectionError("events stream down")
    outcome, _ = r.deliver(env)
    assert outcome.state == "published"  # the reply does not wait for the fact
    assert len(r.ledger.pending_outbox()) == 1 and not r.bus.facts_by_id
    assert r.pipeline.drain_outbox() == 0  # still down, still pending
    r.bus.fail_fact = None
    assert r.pipeline.drain_outbox() == 1
    assert r.ledger.pending_outbox() == [] and len(r.bus.facts_by_id) == 1
