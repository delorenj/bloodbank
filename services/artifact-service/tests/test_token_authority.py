"""Story 3.3: token authority and the R2 publish order, one test per I/O-matrix row, over fakes.

One name has one URL: the ledger binding, else the newest R2 page for the name, else the token the
client sent decides it, the service keeps that token and says ``url_changed`` when the client sent
another. The publish order is put (skipping what the sink already holds), verify, purge the page,
public check, prune, purge the pruned URLs."""
from __future__ import annotations

import hashlib
import logging
import threading
import time

import pytest

from artifact_service import contract, pipeline as pipeline_mod
from artifact_service.pipeline import MAX_DELIVER
from conftest import (
    VIDEO_TOKEN,
    assert_wire_valid,
    make_video_command,
)

NAME = "contract-probe-video"
T1 = "1" * 32
T2 = "2" * 32
EXISTING = "e" * 24
BOUND = "b" * 16


@pytest.fixture
def v(rig):
    return rig(video=True)


def replies(r):
    return r.bus.reply_docs()


def terminal(r):
    return [d for d in replies(r) if d["data"]["state"] != "accepted"][-1]


def url_of(token, name=NAME):
    return f"https://v.delo.sh/{token}/{name}"


def paths_under(r, token):
    return sorted(k[len(token) + 1 :] for k in r.vsink.keys() if k.startswith(token + "/"))


def put_page(r, token, name=NAME, body=b"<html>legacy</html>"):
    r.vsink.objects[f"{token}/{name}"] = (body, "text/html", "x")


# ---------------------------------------------------------------- first publish


def test_a_first_publish_keeps_the_sent_token_binds_it_and_purges_the_page(v):
    env = make_video_command(v, token=T1)
    outcome, _ = v.deliver(env)
    assert outcome.state == "published"
    accepted, published = replies(v)
    for doc in (accepted, published):
        assert doc["data"]["artifact"]["entry_url"] == url_of(T1)
        assert "url_changed" not in doc["data"]
    assert v.ledger.video_token(NAME) == T1
    assert v.ledger.token_overrides() == []
    assert v.purger.calls[0] == [url_of(T1)]  # the page URL, purged before anything is pruned
    assert paths_under(v, T1) and not any(k for k in v.vsink.keys() if not k.startswith(T1 + "/"))
    # every put carried the sha256 it must verify against
    for key in v.vsink.keys():
        assert v.vsink.shas[key] == hashlib.sha256(v.vsink.objects[key][0]).hexdigest()
    assert_wire_valid(v.bus)


def test_the_binding_spares_the_r2_listing_on_the_next_publish_of_the_name(v):
    v.deliver(make_video_command(v, token=T1))
    assert v.vsink.find_calls == 1
    v.deliver(make_video_command(v, token=T1, title="Again", requested_at="2026-12-04T16:20:00Z"))
    assert v.vsink.find_calls == 1


# ---------------------------------------------------------------- R2 and the ledger decide


def test_a_name_already_in_r2_keeps_its_token_and_says_url_changed(v):
    put_page(v, EXISTING)
    env = make_video_command(v, token=T1)
    outcome, _ = v.deliver(env)
    assert outcome.state == "published", terminal(v)
    accepted, published = replies(v)
    for doc in (accepted, published):
        assert doc["data"]["url_changed"] is True
        assert doc["data"]["artifact"]["entry_url"] == url_of(EXISTING)
    (fact,) = v.bus.fact_docs()
    assert fact["data"]["artifact"]["entry_url"] == url_of(EXISTING)
    assert NAME in paths_under(v, EXISTING) and len(paths_under(v, EXISTING)) == 4
    assert paths_under(v, T1) == []  # nothing under the sent token
    assert v.ledger.video_token(NAME) == EXISTING
    (row,) = v.ledger.token_overrides()
    assert (row["command_id"], row["name"], row["sent_token"], row["kept_token"]) == (
        env["command_id"], NAME, T1, EXISTING,
    )
    assert v.purger.calls[0] == [url_of(EXISTING)]
    assert_wire_valid(v.bus)


def test_the_newest_r2_page_wins_when_several_tokens_hold_the_name(v):
    put_page(v, "a" * 16)
    v.vsink.stamps["a" * 16 + "/" + NAME] = 1
    put_page(v, "c" * 16)
    v.vsink.stamps["c" * 16 + "/" + NAME] = 5
    v.deliver(make_video_command(v, token=T1))
    assert replies(v)[-1]["data"]["artifact"]["entry_url"] == url_of("c" * 16)


def test_the_ledger_binding_wins_over_r2_and_the_sent_token(v):
    v.ledger.bind_video_token(NAME, BOUND, "sent", "00000000-0000-4000-8000-000000000001", "2026-12-04T15:00:00Z")
    put_page(v, BOUND)  # the binding is live: its token still serves the name
    v.vsink.stamps[f"{BOUND}/{NAME}"] = 1
    put_page(v, EXISTING)
    v.vsink.stamps[f"{EXISTING}/{NAME}"] = 5  # a NEWER page for the name under another token
    outcome, _ = v.deliver(make_video_command(v, token=T1))
    assert outcome.state == "published"
    assert replies(v)[-1]["data"]["url_changed"] is True
    assert replies(v)[-1]["data"]["artifact"]["entry_url"] == url_of(BOUND)
    assert paths_under(v, BOUND) and paths_under(v, T1) == []
    assert v.vsink.find_calls == 0  # the ledger answered; R2 was not listed


def test_a_binding_for_the_sent_token_says_nothing(v):
    v.ledger.bind_video_token(NAME, T1, "sent", "00000000-0000-4000-8000-000000000001", "2026-12-04T15:00:00Z")
    v.deliver(make_video_command(v, token=T1))
    assert all("url_changed" not in d["data"] for d in replies(v))
    assert v.ledger.token_overrides() == []


def test_an_r2_listing_failure_is_transient(v):
    v.vsink.fail_find = RuntimeError("R2 down")
    outcome, delivery = v.deliver(make_video_command(v, token=T1))
    assert outcome.disposition == "nak" and delivery.naks and v.states() == []
    assert v.ledger.video_token(NAME) is None  # nothing was decided


# ---------------------------------------------------------------- concurrent first publish


def test_sequential_first_publishes_of_one_name_share_the_first_token(v):
    first = make_video_command(v, token=T1)
    second = make_video_command(v, token=T2, requested_at="2026-12-04T16:20:00Z", title="Second")
    v.deliver(first)
    v.deliver(second)
    docs = [d for d in replies(v) if d["data"]["command_id"] == second["command_id"]]
    assert [d["data"]["state"] for d in docs] == ["accepted", "published"]
    assert all(d["data"]["url_changed"] is True and d["data"]["artifact"]["entry_url"] == url_of(T1) for d in docs)
    assert paths_under(v, T2) == [] and paths_under(v, T1)
    (row,) = v.ledger.token_overrides()
    assert (row["command_id"], row["sent_token"], row["kept_token"]) == (second["command_id"], T2, T1)


def test_the_bound_token_wins_over_a_stale_pre_lock_resolution(v, monkeypatch):
    first = make_video_command(v, token=T1)
    second = make_video_command(v, token=T2, requested_at="2026-12-04T16:20:00Z", title="Second")
    v.deliver(first)
    # the second command resolved before the first bound: it saw nothing and chose its own token
    monkeypatch.setattr(pipeline_mod.Pipeline, "_resolve_token", lambda self, delivery, view: (T2, "sent"))
    v.deliver(second)
    accepted, published = [d for d in replies(v) if d["data"]["command_id"] == second["command_id"]]
    assert "url_changed" not in accepted["data"] and accepted["data"]["artifact"]["entry_url"] == url_of(T2)
    assert published["data"]["url_changed"] is True and published["data"]["artifact"]["entry_url"] == url_of(T1)
    assert paths_under(v, T2) == [] and v.ledger.video_token(NAME) == T1
    assert len(v.ledger.token_overrides()) == 1
    assert_wire_valid(v.bus)


def test_two_machines_publishing_a_new_name_at_once_get_one_url(v):
    v.vsink.find_barrier = threading.Barrier(2)  # both resolve before either binds
    a = make_video_command(v, token=T1, command_id="aaaaaaaa-0000-4000-8000-000000000001")
    b = make_video_command(v, token=T2, command_id="bbbbbbbb-0000-4000-8000-000000000002",
                           requested_at="2026-12-04T16:10:01Z")
    outcomes = {}

    def run(env):
        outcomes[env["command_id"]], _ = v.deliver(env)

    threads = [threading.Thread(target=run, args=(e,)) for e in (a, b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    # One clip from two machines is one content at one name: the second is answered from the first
    # (epic 3 gate: the token is not part of the content), under the first one's URL.
    assert sorted(o.state for o in outcomes.values()) == ["duplicate", "published"]
    winner = v.ledger.video_token(NAME)
    assert winner in (T1, T2)
    loser = T2 if winner == T1 else T1
    assert paths_under(v, loser) == [] and paths_under(v, winner)
    finals = [d for d in replies(v) if d["data"]["state"] in ("published", "duplicate")]
    assert {d["data"]["artifact"]["entry_url"] for d in finals} == {url_of(winner)}
    assert sorted(d["data"].get("url_changed", False) for d in finals) == [False, True]
    (row,) = v.ledger.token_overrides()
    assert (row["sent_token"], row["kept_token"]) == (loser, winner)
    assert_wire_valid(v.bus)


# ---------------------------------------------------------------- two slugs, one name


def test_two_slugs_sending_one_name_share_an_ordering_location_and_one_url(v):
    a = make_video_command(v, slug="alpha", token=T1)
    b = make_video_command(v, slug="beta", token=T1, requested_at="2026-12-04T16:20:00Z", title="From beta")
    va, vb = contract.validate_command(a), contract.validate_command(b)
    assert va.location == vb.location == f"r2-video|{NAME}"
    assert va.artifact_id != vb.artifact_id  # the wire ids keep the slug
    v.deliver(a)
    outcome, _ = v.deliver(b)
    assert outcome.state == "published", terminal(v)  # not token_conflict
    # DW-40: the location keeps the identity of the project that first published the name, so beta's
    # head key is alpha's formula and every fact and reply names alpha's artifact id.
    head = v.ledger.head(f"r2-video|{NAME}")
    claimed_b = contract.validate_command(b).with_identity("alpha", "alpha", va.artifact_id)
    assert (head["slug"], head["head_key"]) == ("alpha", claimed_b.dedupe_key)
    assert {d["data"]["artifact"]["artifact_id"] for d in replies(v) if "artifact" in d["data"]} == {va.artifact_id}
    assert {d["data"]["project"]["slug"] for d in v.bus.fact_docs()} == {"alpha"}
    assert len(v.bus.fact_docs()) == 2
    assert {d["data"]["artifact"]["entry_url"] for d in replies(v)} == {url_of(T1)}
    assert paths_under(v, T1) and v.vsink.deletes  # beta replaced alpha's media under the one URL


def test_two_slugs_sending_one_name_serialize_on_one_head(v):
    active = []
    peak = []
    real = v.vsink.put_file

    def watched(key, path, ct, cc, sha):
        active.append(1)
        peak.append(len(active))
        time.sleep(0.05)
        try:
            return real(key, path, ct, cc, sha)
        finally:
            active.pop()

    v.vsink.put_file = watched
    a = make_video_command(v, slug="alpha", token=T1)
    b = make_video_command(v, slug="beta", token=T1, requested_at="2026-12-04T16:20:00Z")
    threads = [threading.Thread(target=v.deliver, args=(e,)) for e in (a, b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert peak and max(peak) == 1
    # Identical content under one name is one artifact whichever project sends it: whichever came
    # second finds the head it just left (DW-21 for r2-video), so it is `duplicate`, not a second build.
    assert sorted(s for s in v.states() if s != "accepted") == ["duplicate", "published"]


# ---------------------------------------------------------------- partial upload, republish


def test_a_partial_upload_resumes_without_putting_the_media_twice(v):
    v.vsink.fail_put = OSError("R2 reset")
    v.vsink.fail_put_key = lambda key: key.endswith("/" + NAME)  # the page, which goes last
    env = make_video_command(v, token=T1)
    outcome, delivery = v.deliver(env)
    assert outcome.disposition == "nak" and delivery.naks
    media = [k for k in v.vsink.keys()]
    assert len(media) == 3 and not any(k.endswith("/" + NAME) for k in media)  # media went up, the page did not
    assert v.work_dirs() == [env["idempotency_key"]]  # the finished encode is kept for the resume

    v.vsink.fail_put = None
    outcome, _ = v.deliver(env, n=2)
    assert outcome.state == "published"
    assert len(v.runner.encodes()) == 1  # no second encode
    assert len(v.vsink.put_keys) == 4 and len(set(v.vsink.put_keys)) == 4  # no media object uploaded twice
    (fact,) = v.bus.fact_docs()
    assert paths_under(v, T1) == sorted(f["path"] for f in fact["data"]["artifact"]["files"])
    assert v.work_dirs() == []


def test_republishing_a_changed_clip_replaces_the_page_and_prunes_the_old_media_after_the_purge(v):
    v.deliver(make_video_command(v, token=T1))
    old = set(v.vsink.keys())
    again = make_video_command(
        v, token=T1, source=b"A-DIFFERENT-SOURCE" * 50, title="Changed", requested_at="2026-12-04T16:20:00Z"
    )
    v.deliver(again)
    new = set(v.vsink.keys())
    pruned_keys = old - new
    assert len(new) == 4 and pruned_keys and not any(k.endswith("/" + NAME) for k in pruned_keys)
    assert set(v.vsink.deletes) == pruned_keys  # the unchanged captions keep their hashed key
    assert len(v.purger.calls) == 3
    assert v.purger.calls[1] == [url_of(T1)]  # the new page is purged first ...
    assert sorted(v.purger.calls[2]) == sorted(url_of(T1, k[len(T1) + 1 :]) for k in pruned_keys)  # ... then the pruned
    purges = [i for i, e in enumerate(v.log) if e == "purge"]
    assert purges[1] < v.log.index("vdelete") < purges[2]
    assert_wire_valid(v.bus)


def test_a_failed_page_purge_still_publishes_but_keeps_the_old_media(v, caplog):
    v.deliver(make_video_command(v, token=T1))
    old = set(v.vsink.keys())
    v.purger.fail_when = lambda urls: urls == [url_of(T1)]
    again = make_video_command(
        v, token=T1, source=b"A-DIFFERENT-SOURCE" * 50, title="Changed", requested_at="2026-12-04T16:20:00Z"
    )
    with caplog.at_level(logging.WARNING, logger="artifact_service"):
        outcome, _ = v.deliver(again)
    assert outcome.state == "published"
    assert v.vsink.deletes == [] and old <= set(v.vsink.keys())  # nothing pruned this time
    assert any("page cache purge failed" in r.getMessage() for r in caplog.records)
    assert not any(str(v.work_root) in r.getMessage() for r in caplog.records)
    # the next publish of the name prunes everything stale
    v.purger.fail_when = None
    third = make_video_command(
        v, token=T1, source=b"THIRD-SOURCE" * 50, title="Third", requested_at="2026-12-04T16:30:00Z"
    )
    v.deliver(third)
    assert len(v.vsink.keys()) == 4 and v.vsink.deletes


def test_a_failed_pruned_url_purge_is_logged_and_does_not_change_the_reply(v, caplog):
    v.deliver(make_video_command(v, token=T1))
    v.purger.fail_when = lambda urls: urls != [url_of(T1)]
    again = make_video_command(
        v, token=T1, source=b"A-DIFFERENT-SOURCE" * 50, title="Changed", requested_at="2026-12-04T16:20:00Z"
    )
    with caplog.at_level(logging.WARNING, logger="artifact_service"):
        outcome, _ = v.deliver(again)
    assert outcome.state == "published" and v.vsink.deletes
    assert any("pruned-object cache purge failed" in r.getMessage() for r in caplog.records)


def test_the_page_is_purged_even_when_it_was_not_re_put(v):
    env = make_video_command(v, token=T1)
    v.deliver(env)
    # the same encode redelivered as a fresh command: every output already matches, nothing is put
    puts = v.vsink.put_count
    resend = make_video_command(v, token=T1, command_id="cccccccc-0000-4000-8000-000000000003")
    v.deliver(resend)
    assert v.vsink.put_count == puts
    assert v.states()[-1] == "duplicate" and len(v.purger.calls) == 1  # a duplicate publishes nothing


# ---------------------------------------------------------------- public check


def test_a_page_whose_public_bytes_differ_is_transient(v):
    v.vcheck.fail = RuntimeError("public check: the served bytes differ")
    v.vcheck.fail_when = lambda url, full: full
    env = make_video_command(v, token=T1)
    outcome, delivery = v.deliver(env)
    assert outcome.disposition == "nak" and delivery.naks and "published" not in v.states()
    assert v.ledger.row(env["command_id"]) is None
    page_checks = [c for c in v.vcheck.calls if c[3]]
    assert page_checks and page_checks[0][0] == url_of(T1)


def test_a_media_object_missing_publicly_is_transient_and_exhaustion_is_failed(v):
    v.vcheck.fail = RuntimeError("public check: HTTP 404")
    v.vcheck.fail_when = lambda url, full: url.endswith(".mp4")
    env = make_video_command(v, token=T1)
    outcome, delivery = v.deliver(env)
    assert outcome.disposition == "nak"
    outcome, _ = v.deliver(env, n=MAX_DELIVER)
    assert outcome.state == "failed" and outcome.code == "retries_exhausted"
    assert len(v.ledger.dead_letters()) == 1


def test_the_public_check_hashes_the_page_and_measures_the_media(v):
    v.deliver(make_video_command(v, token=T1))
    (fact,) = v.bus.fact_docs()
    by_path = {f["path"]: f for f in fact["data"]["artifact"]["files"]}
    calls = {url.rsplit("/", 1)[-1]: (sha, size, full) for url, sha, size, full in v.vcheck.calls}
    assert set(calls) == set(by_path)
    for path, (sha, size, full) in calls.items():
        assert (sha, size) == (by_path[path]["sha256"], by_path[path]["bytes"])
        assert full is (path == NAME)


def test_without_a_purger_or_a_check_the_publish_still_prunes(rig):
    r = rig(video=True)
    r.pipeline.ports.purger = None
    r.pipeline.ports.video_check = None
    r.deliver(make_video_command(r, token=T1))
    r.deliver(make_video_command(r, token=T1, source=b"CHANGED" * 80, requested_at="2026-12-04T16:20:00Z"))
    assert r.vsink.deletes and len(r.vsink.keys()) == 4


# ---------------------------------------------------------------- replies


def test_a_duplicate_of_a_kept_token_reply_carries_url_changed(v):
    first = make_video_command(v, token=T1)
    v.deliver(first)
    sent_other = make_video_command(v, token=T2, requested_at="2026-12-04T16:20:00Z")
    v.deliver(sent_other)
    v.deliver(make_video_command(v, token=T2, requested_at="2026-12-04T16:20:00Z",
                                 command_id="dddddddd-0000-4000-8000-000000000004"))
    accepted, duplicate = [d for d in replies(v) if d["data"]["command_id"] == "dddddddd-0000-4000-8000-000000000004"]
    assert duplicate["data"]["state"] == "duplicate" and duplicate["data"]["url_changed"] is True
    assert accepted["data"]["url_changed"] is True
    assert duplicate["data"]["artifact"]["entry_url"] == url_of(T1)
    assert len(v.ledger.token_overrides()) == 2  # one row per overridden command
    assert_wire_valid(v.bus)


def test_a_replay_of_a_url_changed_reply_is_byte_identical(v):
    put_page(v, EXISTING)
    env = make_video_command(v, token=T1)
    v.deliver(env)
    before = [p for p, _ in v.bus.replies]
    v.deliver(env)
    assert v.bus.replies[-1][0] == before[-1]  # the stored final reply, resent as it was


def test_a_superseded_reply_carries_no_url_changed(v):
    put_page(v, EXISTING)
    new = make_video_command(v, token=T1, requested_at="2026-12-04T16:30:00Z")
    v.deliver(new)
    old = make_video_command(v, token=T1, requested_at="2026-12-04T16:10:00Z", title="Older",
                             command_id="eeeeeeee-0000-4000-8000-000000000005")
    v.deliver(old, headers={"Bb-Resend": "1"})
    last = terminal(v)
    assert last["data"]["state"] == "superseded" and "url_changed" not in last["data"]


def test_url_changed_only_rides_a_reply_with_an_r2_video_artifact():
    from datetime import datetime, timezone

    env = make_video_command()
    view = contract.validate_command(env)
    ids = dict(command_id=env["command_id"], idempotency_key=env["idempotency_key"], slug="bloodbank")
    now = datetime(2026, 12, 4, tzinfo=timezone.utc)
    on = contract.build_reply(**ids, state="accepted", now=now, view=view, url_changed=True)
    assert on["data"]["url_changed"] is True
    off = contract.build_reply(**ids, state="accepted", now=now, view=view)
    assert "url_changed" not in off["data"]
    rejected = contract.build_reply(
        **ids, state="rejected", now=now, url_changed=True,
        error={"code": "x_y", "message": "no", "retryable": False},
    )
    assert "url_changed" not in rejected["data"]


# ---------------------------------------------------------------- a token that conflicts never sticks


def test_a_token_conflict_does_not_leave_the_name_bound_to_that_token(v):
    v.vsink.objects[f"{T1}/other-video"] = (b"<html>", "text/html", "x")
    env = make_video_command(v, token=T1)
    outcome, _ = v.deliver(env)
    assert (outcome.state, outcome.code) == ("rejected", "token_conflict")
    assert v.ledger.video_token(NAME) is None and v.ledger.token_overrides() == []
    # a fresh token publishes cleanly, without a url_changed
    outcome, _ = v.deliver(make_video_command(v, token=T2, requested_at="2026-12-04T16:20:00Z"))
    assert outcome.state == "published"
    assert replies(v)[-1]["data"]["artifact"]["entry_url"] == url_of(T2)
    assert "url_changed" not in replies(v)[-1]["data"]


# ---------------------------------------------------------------- the heartbeat over a slow sink


def test_heartbeat_sends_progress_while_a_put_blocks(v, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "HEARTBEAT_S", 0.02)
    v.vsink.put_delay = 0.3
    env = make_video_command(v, token=T1)
    delivery = v.delivery(env)
    inside = []
    real = v.vsink.put_file

    def counting(key, path, ct, cc, sha):
        before = delivery.progress_calls
        try:
            return real(key, path, ct, cc, sha)
        finally:
            inside.append(delivery.progress_calls - before)

    v.vsink.put_file = counting
    outcome = v.pipeline.handle(delivery)
    assert outcome.state == "published"
    # the worker is blocked inside put_file: only the heartbeat thread can have sent these
    assert inside and all(n >= 5 for n in inside), inside


def test_heartbeat_sends_progress_while_the_verify_and_the_listing_block(v, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "HEARTBEAT_S", 0.02)
    env = make_video_command(v, token=T1)
    delivery = v.delivery(env)
    seen = {}

    def slow(name, real):
        def wrapper(*a, **kw):
            before = delivery.progress_calls
            time.sleep(0.2)
            try:
                return real(*a, **kw)
            finally:
                seen.setdefault(name, []).append(delivery.progress_calls - before)

        return wrapper

    v.vsink.find_token = slow("find", v.vsink.find_token)
    v.vsink.list_keys = slow("list", v.vsink.list_keys)
    v.purger.purge = slow("purge", v.purger.purge)
    outcome = v.pipeline.handle(delivery)
    assert outcome.state == "published"
    for name, counts in seen.items():
        assert all(n >= 4 for n in counts), (name, counts)
    assert set(seen) == {"find", "list", "purge"}


# ---------------------------------------------------------------- epic 3 gate: a binding names something stored


def drop_token(r, token):
    """What legacy ``video.py --delete NAME`` does: every key under the token, and no word to the service."""
    for key in [k for k in r.vsink.keys() if k.startswith(token + "/")]:
        r.vsink.delete(key)


def docs_of(r, env):
    return [d for d in replies(r) if d["data"]["command_id"] == env["command_id"]]


def test_a_name_deleted_out_of_band_publishes_under_the_token_the_client_sent(v):
    v.deliver(make_video_command(v, token=T1))
    drop_token(v, T1)
    again = make_video_command(v, token=T2, requested_at="2026-12-04T16:20:00Z")  # --new, or a fresh lookup's mint
    outcome, _ = v.deliver(again)
    assert outcome.state == "published", terminal(v)
    for doc in docs_of(v, again):
        assert doc["data"]["artifact"]["entry_url"] == url_of(T2)  # the deleted URL is not revived
        assert "url_changed" not in doc["data"]
    assert v.ledger.video_token(NAME) == T2
    assert paths_under(v, T1) == [] and NAME in paths_under(v, T2)
    assert v.bus.fact_docs()[-1]["data"]["artifact"]["entry_url"] == url_of(T2)
    assert v.ledger.token_overrides() == []
    assert_wire_valid(v.bus)


def test_a_deleted_name_republished_unchanged_is_rebuilt_not_answered_duplicate(v):
    v.deliver(make_video_command(v, token=T1))
    encodes = len(v.runner.encodes())
    drop_token(v, T1)
    outcome, _ = v.deliver(make_video_command(v, token=T2, command_id="dddddddd-0000-4000-8000-0000000000d2"))
    assert outcome.state == "published"
    assert len(v.runner.encodes()) == encodes + 1
    assert NAME in paths_under(v, T2)


def test_a_binding_whose_token_still_holds_media_is_kept(v):
    """A first publish that put its media and died before the page still owns the name: only a
    token holding NOTHING is released."""
    v.ledger.bind_video_token(NAME, BOUND, "sent", "00000000-0000-4000-8000-000000000001", "2026-12-04T15:00:00Z")
    v.vsink.objects[f"{BOUND}/{NAME}-0123456789.mp4"] = (b"partial", "video/mp4", "x")
    outcome, _ = v.deliver(make_video_command(v, token=T1))
    assert outcome.state == "published"
    assert replies(v)[-1]["data"]["artifact"]["entry_url"] == url_of(BOUND)
    assert replies(v)[-1]["data"]["url_changed"] is True
    assert v.ledger.video_token(NAME) == BOUND


def test_a_binding_left_by_a_refused_first_publish_does_not_capture_the_name(v):
    """media_rejected after the bind writes nothing: the next publish of the name is not pinned to
    the dead token."""
    from artifact_service.video import RunResult

    v.runner.overrides.append((lambda argv: "libx264" in argv, RunResult(1, "", "Invalid data found")))
    outcome, _ = v.deliver(make_video_command(v, token=T1))
    assert outcome.state == "rejected" and v.vsink.keys() == []
    v.runner.overrides.clear()
    outcome, _ = v.deliver(make_video_command(v, token=T2, requested_at="2026-12-04T16:20:00Z"))
    assert outcome.state == "published"
    assert replies(v)[-1]["data"]["artifact"]["entry_url"] == url_of(T2)
    assert "url_changed" not in replies(v)[-1]["data"]


# ---------------------------------------------------------------- epic 3 gate: the token is not content


def test_a_rerun_that_sent_another_token_is_a_duplicate_with_no_second_encode(v):
    """A client whose R2 lookup failed mints a fresh token on every run: the wire key differs each
    time, but the service owns the token, so unchanged content at a live name is a duplicate."""
    v.deliver(make_video_command(v, token=T1))
    encodes, puts, facts = len(v.runner.encodes()), v.vsink.put_count, len(v.bus.fact_docs())
    for n, token in enumerate((T2, "3" * 32, "4" * 16)):
        env = make_video_command(v, token=token, command_id=f"cccccccc-0000-4000-8000-00000000000{n}")
        outcome, _ = v.deliver(env)
        assert outcome.state == "duplicate", terminal(v)
        accepted, duplicate = docs_of(v, env)
        assert duplicate["data"]["url_changed"] is True
        assert duplicate["data"]["artifact"]["entry_url"] == url_of(T1)
        assert duplicate["data"]["idempotency_key"] == env["idempotency_key"]  # the wire key is the command's own
    assert len(v.runner.encodes()) == encodes and v.vsink.put_count == puts
    assert len(v.bus.fact_docs()) == facts
    assert_wire_valid(v.bus)


def test_a_second_key_that_lands_on_the_same_fact_answers_duplicate_on_every_resend(v):
    """A renamed source encodes to the same outputs, so the same fact id: its outbox insert is
    ignored. The head remembers the fact id, so the next resend is a duplicate, not another encode."""
    v.runner.content_keyed = True
    first = make_video_command(v, token=T1)
    v.deliver(first)
    (fact,) = v.bus.fact_docs()
    renamed = [
        make_video_command(v, token=T1, source_name="talk-renamed.mp4", command_id=f"eeeeeeee-0000-4000-8000-00000000000{n}")
        for n in range(3)
    ]
    assert renamed[0]["idempotency_key"] != first["idempotency_key"]
    outcome, _ = v.deliver(renamed[0])
    assert outcome.state == "published"
    assert docs_of(v, renamed[0])[-1]["data"]["event_ids"] == [fact["id"]]  # one fact for both keys
    encodes = len(v.runner.encodes())
    for env in renamed[1:]:
        outcome, _ = v.deliver(env)
        assert outcome.state == "duplicate", terminal(v)
        assert docs_of(v, env)[-1]["data"]["event_ids"] == [fact["id"]]
    assert len(v.runner.encodes()) == encodes
    assert v.ledger.head(f"r2-video|{NAME}")["head_fact_id"] == fact["id"]


def test_the_dedupe_key_leaves_the_token_out_and_keeps_everything_else():
    a = contract.validate_command(make_video_command(token=T1))
    b = contract.validate_command(make_video_command(token=T2))
    assert a.idempotency_key != b.idempotency_key  # the wire key (AD-5) still covers the token
    assert a.dedupe_key == b.dedupe_key
    assert a.dedupe_key not in (a.idempotency_key, b.idempotency_key)
    assert contract.validate_command(make_video_command(token=T1, title="Other")).dedupe_key != a.dedupe_key
    assert contract.validate_command(make_video_command(token=T1, slug="beta")).dedupe_key != a.dedupe_key
    page = contract.validate_command(__import__("conftest").make_command())
    assert page.dedupe_key == page.idempotency_key  # page, file and folder are unchanged


# ---------------------------------------------------------------- epic 3 gate: an encode is for one token


def test_a_finished_encode_for_another_token_is_not_reused(v):
    """The page names its own URL: an encode finished under one token is never published under another."""
    x = make_video_command(v, token=T1, command_id="aaaaaaaa-0000-4000-8000-0000000000a1")
    v.vsink.fail_put = OSError("R2 reset")  # every put fails: X nakks with a finished encode and nothing stored
    outcome, _ = v.deliver(x)
    assert outcome.disposition == "nak" and v.vsink.keys() == []
    v.vsink.fail_put = None
    y = make_video_command(v, token=T2, title="Y", requested_at="2026-12-04T16:20:00Z")
    outcome, _ = v.deliver(y)  # T1 holds nothing: the name moves to T2
    assert outcome.state == "published" and v.ledger.video_token(NAME) == T2
    encodes = len(v.runner.encodes())
    outcome, _ = v.deliver(x, n=2)
    assert outcome.state == "published"
    assert len(v.runner.encodes()) == encodes + 1  # re-encoded for T2
    page = v.vsink.objects[f"{T2}/{NAME}"][0].decode("utf-8")
    assert url_of(T2) in page and T1 not in page
