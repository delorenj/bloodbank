"""In-flight redelivery drops; one location is serial; different locations run in parallel."""
from __future__ import annotations

import threading

from conftest import make_command, manifest_keys

WAIT = 10


def start(r, env, outcomes, key, **kwargs):
    def run():
        outcomes[key] = r.deliver(env, **kwargs)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_in_flight_redelivery_is_acked_and_dropped(r):
    env = make_command()
    r.store.gate = threading.Event()
    outcomes = {}
    first = start(r, env, outcomes, "first")
    assert r.store.entered.wait(WAIT)  # the first copy is inside the pipeline, blocked at put

    outcome, delivery = r.deliver(env, n=2)
    assert outcome.disposition == "dropped" and delivery.acked == 1
    assert not r.bus.replies  # the duplicate neither answered nor worked

    r.store.gate.set()
    first.join(WAIT)
    assert outcomes["first"][0].state == "published"
    assert len(r.bus.replies) == 1 and r.store.put_count == 2
    assert r.pipeline._inflight == set()


def test_same_location_is_serial(r):
    one = make_command(files={"index.html": "<p>one</p>\n", "extra.txt": "extra\n"})
    two = make_command(files={"index.html": "<p>two</p>\n"})
    assert one["idempotency_key"] != two["idempotency_key"]
    r.store.gate = threading.Event()
    outcomes = {}
    t1 = start(r, one, outcomes, "one")
    assert r.store.entered.wait(WAIT)
    t2 = start(r, two, outcomes, "two")
    threading.Event().wait(0.4)
    assert r.log.count("put") == 1  # the second command has not started writing
    r.store.gate.set()
    t1.join(WAIT)
    t2.join(WAIT)
    assert outcomes["one"][0].state == "published" and outcomes["two"][0].state == "published"
    assert r.store.keys() == manifest_keys(two)  # applied one after the other: the later wins
    assert r.pipeline._location_locks == {}


def test_different_locations_run_in_parallel(r):
    slow = make_command(name="slow-one", files={"index.html": "<p>s</p>\n"})
    fast = make_command(name="fast-one", files={"index.html": "<p>f</p>\n"})
    r.store.gate = threading.Event()
    r.store.gate_match = "slow-one"
    outcomes = {}
    t_slow = start(r, slow, outcomes, "slow")
    assert r.store.entered.wait(WAIT)
    t_fast = start(r, fast, outcomes, "fast")
    t_fast.join(WAIT)
    assert not t_fast.is_alive() and outcomes["fast"][0].state == "published"
    assert t_slow.is_alive() and "slow" not in outcomes  # still blocked while the other finished
    r.store.gate.set()
    t_slow.join(WAIT)
    assert outcomes["slow"][0].state == "published"
    assert r.pipeline._location_locks == {}


def test_hub_rewrites_are_serial_per_project(r):
    r.hubs.dwell = 0.2
    outcomes = {}
    threads = [
        start(r, make_command(name=f"thing-{i}", files={"index.html": f"<p>{i}</p>\n"}), outcomes, i)
        for i in range(3)
    ]
    [t.join(WAIT) for t in threads]
    assert all(o[0].state == "published" for o in outcomes.values())
    assert r.hubs.calls == 3 and r.hubs.max_active == 1


def test_hub_rewrites_of_different_projects_overlap(r):
    r.hubs.barrier = threading.Barrier(2)  # only passes when both projects are inside hubs at once
    outcomes = {}
    a = start(r, make_command(name="x", slug="alpha"), outcomes, "a")
    b = start(r, make_command(name="x", slug="beta"), outcomes, "b")
    a.join(WAIT)
    b.join(WAIT)
    for key in ("a", "b"):
        assert outcomes[key][0].state == "published"
    replies = r.bus.reply_docs()
    assert len(replies) == 2 and all("indexes" in d["data"] for d in replies)
