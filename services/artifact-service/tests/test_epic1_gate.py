"""Epic 1 gate fixes: deterministic answer failures rejected before any write, stream-sequence
order (AD-12), an honest ``duplicate``, a duplicate that moves the watermark, and +WPI while a
worker waits on a lock or prunes."""
from __future__ import annotations

import threading

import pytest

from artifact_service import pipeline as pipeline_module
from conftest import make_command, manifest_keys, view_of

WAIT = 10
A = {"index.html": "<p>A</p>\n"}
B = {"index.html": "<p>B</p>\n"}


def entry_bytes(r, env):
    return r.store.objects[("minio-projects", manifest_keys(env)[0])][0]


# ---------------------------------------------------------------- answerable before written


def test_an_entry_url_past_the_limit_is_rejected_and_nothing_is_written(r):
    entry = "报告" * 150 + ".html"  # 305 characters in the command, ~2700 once percent-encoded
    env = make_command(files={entry: "<p>x</p>\n"}, entry=entry)
    outcome, delivery = r.deliver(env)
    assert (outcome.disposition, outcome.state, outcome.code) == ("acked", "rejected", "contract_violation")
    assert not delivery.naks and delivery.acked == 1
    assert r.store.put_count == 0 and r.store.keys() == []
    assert r.bus.fact_publishes == [] and len(r.bus.replies) == 1
    reply = r.bus.reply_docs()[0]["data"]
    assert reply["error"]["retryable"] is False
    assert r.ledger.final_reply(env["command_id"]) is not None
    assert r.ledger.dead_letters() == []


def test_a_command_that_validates_is_always_answerable(r):
    """Every limit the reply and fact add over the command schema, driven through handle():
    the answer is published or a permanent rejection, never a retry loop."""
    cases = [
        {"name": "n" * 200, "entry": "e" * 250 + ".html"},
        {"title": "t" * 300},
        {"name": "n" * 200, "title": "t" * 300, "entry": "界" * 100 + ".html"},
    ]
    for i, kw in enumerate(cases):
        kw = dict(kw)
        entry = kw.pop("entry", None)
        files = {entry or "index.html": "<p>x</p>\n"}
        env = make_command(files=files, entry=entry, **({"name": "x" * 190 + f"-{i}"} | kw))
        outcome, delivery = r.deliver(env)
        assert outcome.disposition == "acked" and not delivery.naks, kw
        assert outcome.state in ("published", "rejected"), kw
        if outcome.state == "rejected":
            assert not any(
                k.startswith(view_of(env).prefix) for k in r.store.keys()
            ), "a rejected command must leave nothing behind"


# ---------------------------------------------------------------- stream-sequence order (AD-12)


def test_an_older_redelivery_never_overwrites_newer_bytes(r):
    a = make_command(files=A, requested_at="2026-12-04T10:00:00Z")
    b = make_command(files=B, requested_at="2026-12-04T10:00:05Z")
    assert r.deliver(b, seq=11)[0].state == "published"  # B won the race for the lock
    outcome, delivery = r.deliver(a, n=2, seq=10)  # A, nak'd earlier, comes back: no Bb-Resend header
    assert outcome.state == "superseded" and delivery.acked == 1
    assert entry_bytes(r, b) == b"<p>B</p>\n"
    assert r.ledger.head(view_of(a).location)["head_key"] == b["idempotency_key"]
    assert r.ledger.head(view_of(a).location)["head_seq"] == 11
    assert len(r.bus.fact_publishes) == 1


def test_a_later_stream_sequence_applies_even_with_an_older_clock(r):
    r.deliver(make_command(files=A, requested_at="2026-12-04T17:00:00Z"), seq=10)
    outcome, _ = r.deliver(make_command(files=B, requested_at="2026-12-04T09:00:00Z"), seq=11)
    assert outcome.state == "published"  # stream order, not the producer's clock, is the order


def test_deliveries_without_a_sequence_are_not_ordered_by_it(r):
    loc = view_of(make_command(files=A)).location
    assert r.deliver(make_command(files=A))[0].state == "published"
    assert r.ledger.head(loc)["head_seq"] is None
    assert r.deliver(make_command(files=B))[0].state == "published"  # no sequence on either side
    assert r.deliver(make_command(files=A), seq=7)[0].state == "published"  # none recorded yet
    assert r.ledger.head(loc)["head_seq"] == 7
    assert r.deliver(make_command(files=B))[0].state == "published"  # a sequence-less one still applies
    assert r.ledger.head(loc)["head_seq"] == 7  # and never lowers the recorded one


def test_head_seq_survives_a_restart(r):
    a = make_command(files=A)
    r.deliver(make_command(files=B, requested_at="2026-12-04T16:00:05Z"), seq=20)
    r.restart()
    assert r.deliver(a, seq=19)[0].state == "superseded"


def test_two_same_location_commands_racing_for_the_lock_end_in_stream_order(r):
    """B (seq 2) takes the location lock first; A (seq 1) arrives while it is held."""
    a = make_command(files={"index.html": "<p>A</p>\n" + "x" * 5000}, requested_at="2026-12-04T10:00:00Z")
    b = make_command(files=B, requested_at="2026-12-04T10:00:05Z")
    r.store.gate = threading.Event()
    out = {}
    tb = threading.Thread(target=lambda: out.setdefault("b", r.deliver(b, seq=2)), daemon=True)
    tb.start()
    assert r.store.entered.wait(WAIT)
    ta = threading.Thread(target=lambda: out.setdefault("a", r.deliver(a, seq=1)), daemon=True)
    ta.start()
    r.store.gate.set()
    tb.join(WAIT)
    ta.join(WAIT)
    assert out["b"][0].state == "published" and out["a"][0].state == "superseded"
    assert entry_bytes(r, b) == b"<p>B</p>\n"


# ---------------------------------------------------------------- duplicate


def test_a_duplicate_does_not_trust_the_ledger_when_storage_was_overwritten(r):
    env = make_command(files=A)
    assert r.deliver(env)[0].state == "published"
    key = ("minio-projects", manifest_keys(env)[0])
    r.store.seed(*key, data=b"<p>legacy writer</p>\n")  # a direct write the ledger never saw
    puts = r.store.put_count
    outcome, _ = r.deliver(make_command(files=A))
    assert outcome.state == "published" and r.store.put_count > puts
    assert entry_bytes(r, env) == b"<p>A</p>\n"
    # and once the bytes are right again, the same command is a duplicate that writes nothing
    puts = r.store.put_count
    assert r.deliver(make_command(files=A))[0].state == "duplicate"
    assert r.store.put_count == puts


def test_a_duplicate_with_a_lost_object_rewrites_it(r):
    env = make_command()
    r.deliver(env)
    del r.store.objects[("minio-projects", manifest_keys(env)[0])]
    assert r.deliver(make_command())[0].state == "published"


def test_a_duplicate_moves_the_watermark_so_an_older_resend_is_superseded(r):
    x = make_command(files=A, requested_at="2026-12-04T16:00:00Z")
    y = make_command(files=B, requested_at="2026-12-04T16:05:00Z")  # spooled, not yet delivered
    z = make_command(files=A, requested_at="2026-12-04T16:10:00Z")
    assert r.deliver(x, seq=1)[0].state == "published"
    assert r.deliver(z, seq=2)[0].state == "duplicate"
    assert r.ledger.head(view_of(x).location)["watermark"] == "2026-12-04T16:10:00Z"
    assert r.ledger.head(view_of(x).location)["head_seq"] == 2
    outcome, _ = r.deliver(y, headers={"Bb-Resend": "1"}, seq=3)
    assert outcome.state == "superseded"
    assert entry_bytes(r, x) == b"<p>A</p>\n"


# ---------------------------------------------------------------- +WPI while waiting


def test_a_worker_waiting_on_the_location_lock_keeps_sending_progress(r, monkeypatch):
    monkeypatch.setattr(pipeline_module, "LOCK_POLL_S", 0.05)
    one = make_command(files={"index.html": "<p>one</p>\n", "extra.txt": "extra\n"})
    two = make_command(files=B)
    r.store.gate = threading.Event()
    out = {}
    t1 = threading.Thread(target=lambda: out.setdefault("one", r.deliver(one)), daemon=True)
    t1.start()
    assert r.store.entered.wait(WAIT)
    waiter = r.delivery(two)
    t2 = threading.Thread(target=lambda: out.setdefault("two", r.pipeline.handle(waiter)), daemon=True)
    t2.start()
    threading.Event().wait(0.4)
    waiting_calls = waiter.progress_calls
    r.store.gate.set()
    t1.join(WAIT)
    t2.join(WAIT)
    assert waiting_calls >= 4  # the 2 steps before the lock plus polls while blocked on it
    assert out["two"].state == "published"


def test_pruning_sends_progress_per_deleted_key(r):
    def calls(stale):
        name = f"prune-{stale}"
        for i in range(stale):
            r.store.seed("minio-projects", f"bloodbank/2026-12-04/{name}/old{i}.txt")
        outcome, delivery = r.deliver(make_command(name=name, files=A))
        assert outcome.state == "published"
        return delivery.progress_calls

    assert calls(20) - calls(0) >= 20
