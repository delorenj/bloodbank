"""Story 5.3: ``artifact.delete`` through the service, one test per I/O-matrix row over fakes.

A delete runs on the create durable, under the same per-location lock and the same AD-12 watermark
rule. It removes the objects, purges the Cloudflare edge for r2-video through a durable queue, sets
the tombstone, commits the ``deleted`` fact with the ledger row, and answers on the delete reply
subject. Never a ``published`` fact, never a URL, token or path in a delete fact.
"""
from __future__ import annotations

import json
import uuid

import pytest

from artifact_service import contract, metrics
from artifact_service.hubs import StoreHubs
from artifact_service.pipeline import MAX_DELIVER
from conftest import (
    PUBLIC,
    Crash,
    assert_wire_valid,
    make_command,
    make_delete_command,
    manifest_keys,
)

NAME = "contract-probe-artifact-create"
T_OLD = "0" * 16
T_NEW = "f" * 32
VIDEO_NAME = "contract-probe-video"
TOKEN = "0123456789abcdef" * 2  # the fixtures' fake share token

DELETE_REPLY = "bloodbank.rpy.project.artifact.delete"
DELETED_FACT = "bloodbank.evt.project.artifact.deleted"
CREATE_REPLY = "bloodbank.rpy.project.artifact.create"
PUBLISHED_FACT = "bloodbank.evt.project.artifact.published"


HUB_TOKEN = "0123456789abcdef"
HUB = f"index-{HUB_TOKEN}.html"


def real_hubs(r):
    """The real StoreHubs on the fake store (a restart keeps it)."""
    r.hubs = r.pipeline.ports.hubs = StoreHubs(r.store, HUB_TOKEN, PUBLIC)
    return r


def day_index(r) -> str:
    return r.store.objects[("minio-projects", f"bloodbank/2026-12-04/{HUB}")][0].decode()


def project_index(r) -> str:
    return r.store.objects[("minio-projects", f"bloodbank/{HUB}")][0].decode()


@pytest.fixture
def v(rig):
    return rig(video=True)


def last_reply(r):
    return r.bus.reply_docs()[-1]


def delete_facts(r):
    return [d for d in r.bus.fact_docs() if d["type"] == contract.DELETED_TYPE]


def location_of(env):
    return contract.validate_delete(env).location


def put_video(r, token, name=VIDEO_NAME, extra=("poster.jpg", "captions.srt", "media.mp4")):
    r.vsink.objects[f"{token}/{name}"] = (b"<html>page</html>", "text/html", "x")
    r.vsink.shas[f"{token}/{name}"] = "a" * 64
    for path in extra:
        r.vsink.objects[f"{token}/{path}"] = (b"bytes", "video/mp4", "y")
        r.vsink.shas[f"{token}/{path}"] = "b" * 64


# ---------------------------------------------------------------- matrix: delete a live page


def test_delete_a_live_page(r):
    create = make_command()
    assert r.deliver(create)[0].state == "published"
    hubs = r.hubs.calls
    env = make_delete_command()
    outcome, delivery = r.deliver(env)
    assert (outcome.disposition, outcome.state) == ("acked", "deleted") and delivery.acked == 1
    assert r.store.keys() == []  # every object under <slug>/<date>/<name>/ is gone
    assert r.hubs.calls == hubs + 1  # the day and project indexes are rewritten
    head = r.ledger.head(location_of(env))
    assert head["deleted"] == 1
    reply = last_reply(r)
    assert reply["type"] == contract.DELETE_TYPE and reply["kind"] == "reply"
    assert reply["data"]["state"] == "deleted"
    assert reply["data"]["artifact"]["objects_deleted"] == len(manifest_keys(create))
    assert reply["causationid"] == env["command_id"] == reply["data"]["command_id"]
    fact = delete_facts(r)[0]
    assert reply["data"]["event_ids"] == [fact["id"]]
    assert fact["id"] == str(contract.uuid.uuid5(contract.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, env["idempotency_key"] + "|deleted"))
    assert fact["causationid"] == env["command_id"]
    assert fact["data"]["artifact"]["objects_deleted"] == len(manifest_keys(create))
    assert fact["data"]["origin"]["basis"] == "artifact_service"
    assert len([d for d in r.bus.fact_docs() if d["type"] == contract.FACT_TYPE]) == 1  # no new `published`
    assert r.ledger.pending_outbox() == []
    assert_wire_valid(r.bus)


def test_a_delete_never_touches_a_sibling_name(r):
    r.deliver(make_command(name="page"))
    r.deliver(make_command(name="page-two"))
    r.store.seed("minio-projects", "bloodbank/2026-12-04/page2/index.html")
    assert r.deliver(make_delete_command(name="page"))[0].state == "deleted"
    assert all(k.startswith(("bloodbank/2026-12-04/page-two/", "bloodbank/2026-12-04/page2/")) for k in r.store.keys())
    assert r.store.keys()  # the siblings stand


def test_a_failing_hub_rewrite_never_fails_the_delete(r):
    r.deliver(make_command())
    r.hubs.raises = RuntimeError("hub store down")
    assert r.deliver(make_delete_command())[0].state == "deleted"
    assert r.store.keys() == []


@pytest.mark.parametrize("host", ["minio-share", "minio-private"])
def test_delete_a_share_and_a_private_artifact(r, host):
    share, private = host == "minio-share", host == "minio-private"
    create = make_command(share=share, private=private)
    assert r.deliver(create)[0].state == "published"
    assert r.store.keys(host)
    env = make_delete_command(host=host)
    outcome, _ = r.deliver(env)
    assert outcome.state == "deleted"
    assert r.store.keys(host) == []
    reply, fact = last_reply(r), delete_facts(r)[0]
    assert reply["data"]["artifact"]["host"] == host == fact["data"]["artifact"]["host"]
    if share:
        sha = contract.validate_delete(env).share_token_sha256
        assert reply["data"]["artifact"]["share_token_sha256"] == sha == fact["data"]["artifact"]["share_token_sha256"]
    blob = json.dumps([reply, fact]) + r.table_text()
    assert TOKEN not in blob  # AD-19: the token never leaves, never lands in the ledger
    assert "http" not in json.dumps(fact)  # a delete fact carries no URL
    assert_wire_valid(r.bus)


# ---------------------------------------------------------------- matrix: delete a video


def test_delete_a_video_takes_every_token_prefix_purges_pages_first_and_releases_the_binding(v):
    put_video(v, T_OLD)
    put_video(v, T_NEW)
    v.ledger.bind_video_token(VIDEO_NAME, T_NEW, "sent", "c0", "2026-12-04T10:00:00Z")
    env = make_delete_command(host="r2-video", name=VIDEO_NAME)
    outcome, _ = v.deliver(env)
    assert outcome.state == "deleted"
    assert v.vsink.keys() == []  # both prefixes, whole
    assert v.ledger.video_token(VIDEO_NAME) is None  # the name is free for a new token
    assert len(v.purger.calls) == 1
    purged = v.purger.calls[0]
    assert len(purged) == 8 and set(purged) == {
        f"https://v.delo.sh/{t}/{p}" for t in (T_OLD, T_NEW) for p in (VIDEO_NAME, "poster.jpg", "captions.srt", "media.mp4")
    }
    assert purged[0].endswith(f"/{VIDEO_NAME}")  # the bound token's page first
    assert any(u.endswith(f"/{VIDEO_NAME}") for u in purged[:2])
    assert v.ledger.queued_purges(env["command_id"]) == []  # cleared after the purge
    reply = last_reply(v)
    assert reply["data"]["artifact"]["objects_deleted"] == 8 and reply["data"]["artifact"]["host"] == "r2-video"
    assert delete_facts(v)[0]["data"]["artifact"]["objects_deleted"] == 8
    assert_wire_valid(v.bus)


def test_a_purge_failure_naks_and_the_redelivery_purges_the_queued_urls(v):
    put_video(v, T_NEW)
    env = make_delete_command(host="r2-video", name=VIDEO_NAME)
    v.purger.fail_when = lambda urls: True
    outcome, delivery = v.deliver(env)
    assert outcome.disposition == "nak" and delivery.naks and not delivery.acked
    assert v.vsink.keys() == []  # the objects went before the purge
    queued = v.ledger.queued_purges(env["command_id"])
    assert len(queued) == 4 and queued[0].endswith(f"/{VIDEO_NAME}")  # durable, the page first
    assert v.ledger.final_reply(env["command_id"]) is None and delete_facts(v) == []

    v.purger.fail_when = None
    outcome, delivery = v.deliver(env, n=2)
    assert outcome.state == "deleted" and delivery.acked == 1
    assert v.purger.calls[-1] == queued  # exactly the URLs the first delivery queued
    assert v.ledger.queued_purges(env["command_id"]) == []
    reply = last_reply(v)
    assert reply["data"]["artifact"]["objects_deleted"] == 4  # the count survives the redelivery
    assert len(delete_facts(v)) == 1
    assert_wire_valid(v.bus)


def test_a_crash_mid_delete_of_an_unbound_token_finishes_on_the_redelivery(v):
    put_video(v, T_OLD)  # a legacy video: no ledger binding, found only through its page
    env = make_delete_command(host="r2-video", name=VIDEO_NAME)
    v.chaos.arm("vdelete", after=1)  # one object goes, then the process dies
    with pytest.raises(Crash):
        v.deliver(env)
    v.chaos.armed.clear()
    assert f"{T_OLD}/{VIDEO_NAME}" in v.vsink.keys()  # the page goes last, so the token is still findable
    v.restart()
    outcome, _ = v.deliver(env, n=2)
    assert outcome.state == "deleted"
    assert v.vsink.keys() == []  # no orphaned media left behind
    assert last_reply(v)["data"]["artifact"]["objects_deleted"] == 4
    assert len(delete_facts(v)) == 1


def test_a_crash_between_the_purge_and_the_commit_keeps_the_count_and_the_fact(rig):
    v = rig(video=True, recording=True)
    put_video(v, T_NEW)  # no head and no binding: only the queue remembers the objects
    env = make_delete_command(host="r2-video", name=VIDEO_NAME)
    v.chaos.arm("commit.before")
    with pytest.raises(Crash):
        v.deliver(env)
    assert v.vsink.keys() == [] and len(v.purger.calls) == 1
    assert len(v.ledger.queued_purges(env["command_id"])) == 4  # kept until the commit
    v.restart()
    outcome, _ = v.deliver(env, n=2)
    assert outcome.state == "deleted"
    assert last_reply(v)["data"]["artifact"]["objects_deleted"] == 4
    assert len(delete_facts(v)) == 1
    assert v.ledger.queued_purges(env["command_id"]) == []  # cleared after the commit
    assert_wire_valid(v.bus)


def test_a_video_delete_answers_absent_when_nothing_holds_the_name(v):
    outcome, _ = v.deliver(make_delete_command(host="r2-video", name=VIDEO_NAME))
    assert outcome.state == "absent"
    assert v.purger.calls == [] and delete_facts(v) == []


def test_r2_video_with_no_sink_is_rejected_host_not_served(r):
    env = make_delete_command(host="r2-video", name=VIDEO_NAME)
    outcome, delivery = r.deliver(env)
    assert outcome.state == "rejected" and outcome.code == "host_not_served" and delivery.acked == 1
    reply = last_reply(r)
    assert reply["data"]["error"] == {
        "code": "host_not_served", "message": "r2-video is not served by this service", "retryable": False,
    }
    assert reply["subject"] == DELETE_REPLY and r.bus.reply_subjects == [DELETE_REPLY]
    assert_wire_valid(r.bus)


# ---------------------------------------------------------------- matrix: absent / already deleted


def test_nothing_there_is_absent_with_no_fact_and_a_tombstone_at_the_request_time(r):
    env = make_delete_command(requested_at="2026-12-04T17:00:00Z")
    outcome, _ = r.deliver(env)
    assert outcome.state == "absent"
    reply = last_reply(r)
    assert reply["data"]["artifact"]["objects_deleted"] == 0 and "event_ids" not in reply["data"]
    assert r.bus.fact_docs() == [] and r.ledger.pending_outbox() == []
    head = r.ledger.head(location_of(env))
    assert head["deleted"] == 1 and head["watermark"] == "2026-12-04T17:00:00Z"
    assert head["head_fact_id"] is None and head["head_meta_sha256"] == ""
    assert head["head_key"] == env["idempotency_key"]
    assert head["artifact_id"] == reply["data"]["artifact"]["artifact_id"]
    assert_wire_valid(r.bus)


def test_already_deleted_is_absent_and_adds_no_fact(r):
    r.deliver(make_command())
    assert r.deliver(make_delete_command(requested_at="2026-12-04T17:00:00Z"))[0].state == "deleted"
    again = make_delete_command(requested_at="2026-12-04T18:00:00Z")
    assert r.deliver(again)[0].state == "absent"
    assert len(delete_facts(r)) == 1
    assert r.ledger.head(location_of(again))["watermark"] == "2026-12-04T18:00:00Z"


def test_head_live_but_storage_empty_is_deleted_with_zero_objects_and_a_fact(r):
    r.deliver(make_command())
    r.store.objects.clear()  # someone emptied the bucket behind the ledger
    outcome, _ = r.deliver(make_delete_command())
    assert outcome.state == "deleted"
    reply = last_reply(r)
    assert reply["data"]["artifact"]["objects_deleted"] == 0
    assert delete_facts(r)[0]["data"]["artifact"]["objects_deleted"] == 0
    assert reply["data"]["event_ids"] == [delete_facts(r)[0]["id"]]


def test_a_storage_hit_with_no_head_is_deleted(r):
    r.store.seed("minio-projects", f"bloodbank/2026-12-04/{NAME}/index.html")  # published by the legacy path
    outcome, _ = r.deliver(make_delete_command())
    assert outcome.state == "deleted" and r.store.keys() == []
    assert last_reply(r)["data"]["artifact"]["objects_deleted"] == 1


# ---------------------------------------------------------------- matrix: ordering against create


def test_republish_after_delete_is_applied_never_duplicate(r):
    first = make_command(requested_at="2026-12-04T16:00:00Z")
    r.deliver(first)
    r.deliver(make_delete_command(requested_at="2026-12-04T17:00:00Z"))
    again = make_command(requested_at="2026-12-04T18:00:00Z")  # the very same bytes
    outcome, _ = r.deliver(again)
    assert outcome.state == "published"  # AD-5: a tombstoned head never answers duplicate
    assert r.store.keys() == manifest_keys(again)
    assert r.ledger.head(location_of(make_delete_command()))["deleted"] == 0


def test_a_create_sent_before_the_delete_but_delivered_after_is_superseded(r):
    env = make_command(requested_at="2026-12-04T16:00:00Z")
    assert r.deliver(make_delete_command(requested_at="2026-12-04T17:00:00Z"), seq=20)[0].state == "absent"
    outcome, _ = r.deliver(env, seq=10)  # an older sequence, an older intent
    assert outcome.state == "superseded"
    assert r.store.keys() == [] and r.store.put_count == 0  # nothing written
    assert last_reply(r)["subject"] == CREATE_REPLY


def test_a_create_sent_after_the_delete_wins_even_when_the_sequence_is_lower(r):
    r.deliver(make_delete_command(requested_at="2026-12-04T17:00:00Z"), seq=20)
    env = make_command(requested_at="2026-12-04T18:00:00Z")
    outcome, _ = r.deliver(env, seq=10)  # a lower sequence but a strictly newer intent
    assert outcome.state == "published" and r.store.keys() == manifest_keys(env)


def test_a_delete_sent_before_a_create_but_delivered_after_is_superseded_and_deletes_nothing(r):
    r.deliver(make_command(requested_at="2026-12-04T17:00:00Z"), seq=20)
    stale = make_delete_command(requested_at="2026-12-04T16:00:00Z")
    outcome, _ = r.deliver(stale, seq=10)
    assert outcome.state == "superseded"
    assert len(r.store.keys()) == 2  # still there
    reply = last_reply(r)
    assert reply["data"]["artifact"]["objects_deleted"] == 0 and "event_ids" not in reply["data"]
    assert delete_facts(r) == []
    assert r.ledger.head(location_of(stale))["deleted"] == 0  # no tombstone either


def test_a_late_delete_resend_is_superseded_and_a_first_attempt_is_not(r):
    r.deliver(make_command(requested_at="2026-12-04T17:00:00Z"))
    old = make_delete_command(requested_at="2026-12-04T16:00:00Z")
    outcome, _ = r.deliver(old, headers={"Bb-Resend": "1"})
    assert outcome.state == "superseded" and len(r.store.keys()) == 2
    fresh = make_delete_command(requested_at="2026-12-04T16:00:00Z")  # same intent time, a first attempt
    assert r.deliver(fresh)[0].state == "deleted"  # no Bb-Resend, no sequence: it applies


# ---------------------------------------------------------------- matrix: replay


def test_a_resend_of_an_answered_delete_replays_the_stored_reply(r):
    r.deliver(make_command())
    env = make_delete_command()
    r.deliver(env)
    stored = r.bus.replies[-1][0]
    facts, deletes = len(r.bus.fact_publishes), r.log.count("delete")
    outcome, delivery = r.deliver(env, n=2)
    assert outcome.replayed and outcome.state == "deleted" and delivery.acked == 1
    assert r.bus.replies[-1][0] == stored  # byte identical
    assert r.bus.reply_subjects[-1] == DELETE_REPLY
    assert len(r.bus.fact_publishes) == facts and r.log.count("delete") == deletes  # no new delete or fact


def test_a_crash_after_the_delete_before_the_commit_answers_deleted_with_the_same_fact_id(r):
    r.deliver(make_command())
    env = make_delete_command()
    r.chaos.arm("delete", after=1)  # the second object goes, then the process dies
    with pytest.raises(Crash):
        r.deliver(env)
    r.chaos.armed.clear()
    assert r.ledger.final_reply(env["command_id"]) is None  # nothing committed
    r.restart()
    outcome, _ = r.deliver(env, n=2)
    assert outcome.state == "deleted"
    reply = last_reply(r)
    expected = str(uuid.uuid5(contract.PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, env["idempotency_key"] + "|deleted"))
    assert reply["data"]["event_ids"] == [expected] == [d["id"] for d in delete_facts(r)]
    assert r.store.keys() == []


def test_a_crash_after_the_commit_before_the_ack_replays_without_a_second_fact(r):
    r.deliver(make_command())
    env = make_delete_command()
    r.chaos.arm("ack")
    with pytest.raises(Crash):
        r.deliver(env)
    r.restart()
    outcome, _ = r.deliver(env, n=2)
    assert outcome.replayed and outcome.state == "deleted"
    r.pipeline.drain_outbox()
    assert len(delete_facts(r)) == 1


# ---------------------------------------------------------------- matrix: invalid, errors


def test_an_invalid_delete_is_rejected_on_the_delete_reply_subject(r):
    cases = {}
    share = make_delete_command(host="minio-share")
    share["data"]["artifact"]["url_date"] = "2026-12-04"  # a date on a share
    cases["date on share"] = share
    missing = make_delete_command(host="minio-share")
    del missing["data"]["artifact"]["share_token"]
    cases["no token"] = missing
    badkey = make_delete_command()
    badkey["idempotency_key"] = str(uuid.uuid4())
    cases["bad key"] = badkey
    for label, env in cases.items():
        outcome, delivery = r.deliver(env)
        assert (outcome.state, outcome.code) == ("rejected", "contract_violation"), label
        reply = last_reply(r)
        assert reply["type"] == contract.DELETE_TYPE and reply["subject"] == DELETE_REPLY, label
        assert reply["data"]["error"]["retryable"] is False and reply["data"]["error"]["code"] == "contract_violation"
        assert "artifact" not in reply["data"]
        assert delivery.acked == 1
    assert r.bus.reply_subjects == [DELETE_REPLY] * 3
    assert r.store.keys() == [] and r.bus.fact_docs() == []
    assert_wire_valid(r.bus)


def test_the_share_token_never_appears_in_a_rejected_delete_reply(r):
    env = make_delete_command(host="minio-share")
    env["data"]["artifact"]["url_date"] = f"2026-12-04-{TOKEN}"
    r.deliver(env)
    assert TOKEN not in json.dumps(last_reply(r))


def test_a_port_failure_naks_with_backoff_and_deletes_are_retried(r):
    r.deliver(make_command())
    env = make_delete_command()
    original = r.store.delete

    def boom(host, key):
        raise OSError("storage down")

    r.store.delete = boom
    outcome, delivery = r.deliver(env)
    assert outcome.disposition == "nak" and delivery.naks == [1.0] and not delivery.acked
    r.store.delete = original
    assert r.deliver(env, n=2)[0].state == "deleted"


def test_delivery_20_answers_failed_retries_exhausted_and_dead_letters(r):
    r.deliver(make_command())
    env = make_delete_command()

    def boom(host, key):
        raise OSError("storage down")

    r.store.delete = boom
    outcome, delivery = r.deliver(env, n=MAX_DELIVER)
    assert outcome.code == "retries_exhausted" and delivery.acked == 1
    reply = last_reply(r)
    assert reply["type"] == contract.DELETE_TYPE and reply["subject"] == DELETE_REPLY
    assert reply["data"]["state"] == "failed" and reply["data"]["error"]["code"] == "retries_exhausted"
    assert reply["data"]["error"]["retryable"] is True
    assert [d["error_code"] for d in r.ledger.dead_letters()] == ["retries_exhausted"]
    assert r.ledger.dead_letters()[0]["artifact_id"] == contract.validate_delete(env).artifact_id
    assert_wire_valid(r.bus)


# ---------------------------------------------------------------- subjects, ordering location, ids


def test_every_answer_goes_out_on_the_envelopes_own_subject(r):
    r.deliver(make_command())
    r.deliver(make_delete_command())
    r.pipeline.drain_outbox()
    assert r.bus.reply_subjects == [CREATE_REPLY, DELETE_REPLY]
    assert r.bus.fact_subjects == [PUBLISHED_FACT, DELETED_FACT]
    # a replay goes out on the delete subject again
    r.deliver(make_delete_command(command_id=json.loads(r.bus.replies[-1][0])["data"]["command_id"]), n=2)
    assert r.bus.reply_subjects[-1] == DELETE_REPLY


@pytest.mark.parametrize("host,kw", [
    ("minio-projects", {}), ("minio-share", {}), ("minio-private", {}), ("r2-video", {"name": VIDEO_NAME}),
])
def test_a_delete_orders_on_the_same_location_a_create_does(host, kw):
    delete = contract.validate_delete(make_delete_command(host=host, **kw))
    if host == "r2-video":
        assert delete.location == f"r2-video|{VIDEO_NAME}"
        return
    create = contract.validate_command(
        make_command(share=host == "minio-share", private=host == "minio-private")
    )
    assert delete.location == create.location
    assert delete.artifact_id == create.artifact_id  # one artifact, one id, on the wire too


def test_recover_ids_derives_a_delete_key_not_a_create_key():
    env = make_delete_command()
    del env["idempotency_key"]
    rec = contract.recover_ids(env)
    assert rec is not None and rec.type == contract.DELETE_TYPE
    assert rec.idempotency_key == contract.project_artifact_delete_idempotency_key(env["data"])
    create = make_command()
    assert contract.recover_ids(create).type == contract.COMMAND_TYPE


def test_the_delete_fact_is_one_command_one_fact(r):
    r.deliver(make_command())
    env = make_delete_command()
    r.deliver(env)
    fact = delete_facts(r)[0]
    assert fact["id"] == contract.deleted_fact_id(env["idempotency_key"])
    blob = json.dumps(fact)
    assert "http" not in blob and "/" not in json.dumps(fact["data"]["artifact"]["name"])
    assert r.ledger.outbox_envelope(fact["id"]) is not None


# ---------------------------------------------------------------- metrics


def test_deleted_and_absent_are_counted_states_and_deleted_is_a_success():
    stats = metrics.CommandStats()
    stats.record("absent", None, "minio-projects", 0.1, 100.0)
    assert stats.snapshot()["last_success"] is None  # absent is not a success
    stats.record("deleted", None, "r2-video", 0.2, 200.0)
    snap = stats.snapshot()
    assert snap["commands"][("absent", "unknown", "minio-projects")] == 1
    assert snap["commands"][("deleted", "unknown", "r2-video")] == 1
    assert snap["last_success"] == 200.0
    assert 'state="deleted"' in metrics.render(snap) and 'state="absent"' in metrics.render(snap)
    assert "deleted" in metrics.STATES and "absent" in metrics.STATES


def test_the_outcome_of_a_delete_carries_its_host_and_no_kind(r):
    r.deliver(make_command())
    outcome, _ = r.deliver(make_delete_command())
    assert outcome.host == "minio-projects" and outcome.kind is None


def test_a_delete_rewrites_the_real_hubs_so_the_deleted_page_is_no_longer_linked(r):
    real_hubs(r)
    r.deliver(make_command(name="keep", files={"index.html": "<p>keep</p>\n"}))
    r.deliver(make_command(name="gone", files={"index.html": "<p>gone</p>\n"}))
    assert 'href="gone/index.html"' in day_index(r) and 'href="keep/index.html"' in day_index(r)
    assert "2 artifacts" in project_index(r)

    outcome, _ = r.deliver(make_delete_command(name="gone"))
    assert outcome.state == "deleted"
    day = day_index(r)
    assert 'href="gone/index.html"' not in day and 'href="keep/index.html"' in day
    assert "1 artifact" in project_index(r) and "2 artifacts" not in project_index(r)
    assert not [k for k in r.store.keys() if "/gone/" in k]


def test_a_redelivery_after_the_objects_are_gone_still_rewrites_the_hubs(r):
    real_hubs(r)
    r.deliver(make_command(name="keep", files={"index.html": "<p>keep</p>\n"}))
    r.deliver(make_command(name="gone", files={"index.html": "<p>gone</p>\n"}))
    env = make_delete_command(name="gone")
    # What a crash after the object delete and before the hubs leaves behind: the page's objects are
    # gone, the head is still live and both indexes still link the dead page.
    for key in [k for k in r.store.keys() if k.startswith("bloodbank/2026-12-04/gone/")]:
        r.store.objects.pop(("minio-projects", key))
    assert 'href="gone/index.html"' in day_index(r)
    r.restart()
    outcome, _ = r.deliver(env, n=2)  # nothing left to list: objects_deleted is 0, a live head existed
    assert outcome.state == "deleted"
    assert last_reply(r)["data"]["artifact"]["objects_deleted"] == 0
    assert 'href="gone/index.html"' not in day_index(r) and 'href="keep/index.html"' in day_index(r)


def test_an_absent_delete_never_rewrites_the_hubs(r):
    real_hubs(r)
    r.deliver(make_command(name="keep", files={"index.html": "<p>keep</p>\n"}))
    before = dict(r.store.objects)
    outcome, _ = r.deliver(make_delete_command(name="ghost"))
    assert outcome.state == "absent"
    assert r.store.objects == before
