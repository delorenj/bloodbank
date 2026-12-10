"""Every I/O row of the story 1.2 matrix, the AD-10 order and the wire shapes."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from artifact_service import contract
from artifact_service import pipeline as pipeline_mod
from artifact_service.pipeline import MAX_DELIVER, Refusal, TransientError, nak_delay
from conftest import (
    FIXTURES,
    PUBLIC,
    FakeStaging,
    assert_wire_valid,
    make_command,
    manifest_keys,
    project_artifact_create_idempotency_key,
    view_of,
)

A = {"index.html": "<p>A</p>\n"}
B = {"index.html": "<p>B</p>\n"}
LATE = "2026-12-04T15:00:00Z"
EARLY = "2026-12-04T10:00:00Z"
NEWER = "2026-12-04T17:00:00Z"


def last_reply(r):
    return r.bus.reply_docs()[-1]


# ---------------------------------------------------------------- first publish, replay


def test_first_publish(r):
    env = make_command()
    outcome, delivery = r.deliver(env)
    assert (outcome.disposition, outcome.state) == ("acked", "published")
    assert delivery.acked == 1 and not delivery.naks
    assert r.store.keys() == manifest_keys(env)
    assert r.store.objects[("minio-projects", manifest_keys(env)[1])][1] == "text/html; charset=utf-8"
    assert r.store.objects[("minio-projects", manifest_keys(env)[0])][1] == "text/css; charset=utf-8"
    reply = last_reply(r)
    assert reply["data"]["state"] == "published"
    assert reply["data"]["artifact"]["entry_url"] == (
        f"{PUBLIC}/projects/bloodbank/2026-12-04/contract-probe-artifact-create/index.html"
    )
    assert reply["data"]["indexes"]["project_index_url"].startswith(PUBLIC)
    assert reply["causationid"] == env["command_id"]
    assert len(r.bus.facts_by_id) == 1
    fact = r.bus.fact_docs()[0]
    assert reply["data"]["event_ids"] == [fact["id"]] == [env["idempotency_key"]]
    assert fact["data"]["origin"]["basis"] == "artifact_service"
    assert r.ledger.pending_outbox() == []
    assert r.ledger.final_reply(env["command_id"]) is not None
    assert_wire_valid(r.bus)


def test_replay_of_final_row_is_byte_identical(r):
    env = make_command()
    r.deliver(env)
    puts, facts = r.store.put_count, len(r.bus.fact_publishes)
    outcome, delivery = r.deliver(env, n=2)
    assert outcome.replayed and delivery.acked == 1
    assert r.bus.replies[1][0] == r.bus.replies[0][0]
    assert r.store.put_count == puts and len(r.bus.fact_publishes) == facts


# ---------------------------------------------------------------- duplicate / head rules


def test_same_content_at_head_is_duplicate(r):
    first = make_command()
    r.deliver(first)
    puts, facts = r.store.put_count, len(r.bus.fact_publishes)
    outcome, delivery = r.deliver(make_command())
    assert outcome.state == "duplicate" and delivery.acked == 1
    reply = last_reply(r)
    assert reply["data"]["event_ids"] == [first["idempotency_key"]]
    assert reply["data"]["artifact"]["file_count"] == 2
    assert r.store.put_count == puts and len(r.bus.fact_publishes) == facts
    assert_wire_valid(r.bus)


@pytest.mark.parametrize(
    "change",
    [
        {"title": "A different title"},
        {"title": None},
        {"index": False},
        {"media_types": {"index.html": "application/xhtml+xml"}},
    ],
    ids=["title", "no-title", "index-flag", "media-type"],
)
def test_meta_change_is_applied(r, change):
    first = make_command()
    r.deliver(first)
    puts = r.store.put_count
    second = make_command(**change)
    assert second["idempotency_key"] == first["idempotency_key"]
    outcome, _ = r.deliver(second)
    assert outcome.state == "published"
    assert r.store.put_count == puts + 2  # rewritten
    assert last_reply(r)["data"]["event_ids"] == [first["idempotency_key"]]
    assert len(r.bus.facts_by_id) == 1  # same fact id: consumers dedupe it


def test_entry_change_is_applied(r):
    files = {"index.html": "<p>x</p>\n", "other.html": "<p>y</p>\n"}
    r.deliver(make_command(files=files, entry="index.html"))
    outcome, _ = r.deliver(make_command(files=files, entry="other.html"))
    assert outcome.state == "published"


def test_a_b_a_is_never_duplicate(r):
    states = [r.deliver(make_command(files=f))[0].state for f in (A, B, A)]
    assert states == ["published", "published", "published"]
    assert r.store.objects[("minio-projects", manifest_keys(make_command(files=A))[0])][0] == b"<p>A</p>\n"
    ids = [d["data"]["event_ids"][0] for d in r.bus.reply_docs()]
    assert ids[0] == ids[2] != ids[1]


def test_after_tombstone_same_content_is_applied(r):
    first = make_command()
    r.deliver(first)
    loc = view_of(first).location
    assert r.ledger.tombstone(loc)
    outcome, _ = r.deliver(make_command())
    assert outcome.state == "published"
    assert r.ledger.head(loc)["deleted"] == 0
    # and now the head is live again: the next identical command is a duplicate
    assert r.deliver(make_command())[0].state == "duplicate"


# ---------------------------------------------------------------- supersede


def test_late_resend_is_superseded(r):
    r.deliver(make_command(files=A, requested_at=NEWER))
    puts, facts = r.store.put_count, len(r.bus.fact_publishes)
    old = make_command(files=B, requested_at=LATE)
    outcome, delivery = r.deliver(old, headers={"Bb-Resend": "1"})
    assert outcome.state == "superseded" and delivery.acked == 1
    reply = last_reply(r)
    assert "event_ids" not in reply["data"] and reply["data"]["artifact"]["file_count"] == 1
    assert r.store.put_count == puts and len(r.bus.fact_publishes) == facts
    assert r.ledger.final_reply(old["command_id"]) is not None
    assert r.store.objects[("minio-projects", manifest_keys(old)[0])][0] == b"<p>A</p>\n"
    # final: a redelivery replays the stored reply byte-identical
    r.deliver(old, n=2, headers={"Bb-Resend": "2"})
    assert r.bus.replies[-1][0] == r.bus.replies[-2][0]
    assert_wire_valid(r.bus)


def test_clock_behind_without_resend_header_is_applied(r):
    r.deliver(make_command(files=A, requested_at=NEWER))
    outcome, _ = r.deliver(make_command(files=B, requested_at=EARLY))
    assert outcome.state == "published"
    # the watermark never moves backwards
    loc = view_of(make_command(files=B)).location
    assert r.ledger.head(loc)["watermark"] == NEWER


def test_resend_equal_to_watermark_is_applied(r):
    r.deliver(make_command(files=A, requested_at=NEWER))
    assert r.deliver(make_command(files=B, requested_at=NEWER), headers={"bb-resend": "1"})[0].state == "published"


def test_resend_header_zero_is_a_first_attempt(r):
    r.deliver(make_command(files=A, requested_at=NEWER))
    assert r.deliver(make_command(files=B, requested_at=EARLY), headers={"Bb-Resend": "0"})[0].state == "published"


def test_duplicate_is_judged_before_supersede(r):
    r.deliver(make_command(files=A, requested_at=NEWER))
    outcome, _ = r.deliver(make_command(files=A, requested_at=EARLY), headers={"Bb-Resend": "1"})
    assert outcome.state == "duplicate"


# ---------------------------------------------------------------- contract rejection


def test_unparseable_json_is_acked_without_reply(r):
    outcome, delivery = r.deliver(b"{not json")
    assert delivery.acked == 1 and not r.bus.replies and outcome.code == "unrecoverable"


def test_contract_violation_is_rejected_and_ledgered(r):
    env = make_command()
    env["data"]["artifact"]["manifest_sha256"] = "0" * 64
    outcome, delivery = r.deliver(env)
    assert outcome.state == "rejected" and delivery.acked == 1
    reply = last_reply(r)
    assert reply["data"]["error"]["code"] == "contract_violation"
    assert reply["data"]["error"]["retryable"] is False
    assert r.ledger.final_reply(env["command_id"]) is not None
    assert not r.store.objects
    # redelivery replays the same rejection
    r.deliver(env, n=2)
    assert r.bus.replies[1][0] == r.bus.replies[0][0]
    assert_wire_valid(r.bus)


def test_wrong_key_still_answerable(r):
    env = make_command()
    env["idempotency_key"] = "11111111-1111-5111-8111-111111111111"
    outcome, _ = r.deliver(env)
    assert outcome.state == "rejected"
    assert last_reply(r)["data"]["idempotency_key"] == "11111111-1111-5111-8111-111111111111"


@pytest.mark.parametrize("drop", ["ids", "slug", "key"])
def test_unrecoverable_command_is_acked_only(r, drop):
    env = make_command()
    env["data"]["artifact"]["manifest_sha256"] = "0" * 64  # also invalid
    if drop == "ids":
        del env["command_id"], env["id"]
    elif drop == "slug":
        env["data"]["project"] = {}
        env["ordering_key"] = "nonsense"
    else:
        del env["idempotency_key"]
        env["data"]["artifact"] = {"broken": True}
    outcome, delivery = r.deliver(env)
    assert delivery.acked == 1 and not r.bus.replies and outcome.code == "unrecoverable"


def test_a_contract_violation_never_overwrites_a_final_row(r):
    env = make_command()
    r.deliver(env)
    bad = json.loads(json.dumps(env))
    bad["data"]["artifact"]["manifest_sha256"] = "0" * 64  # same command_id, now invalid
    outcome, _ = r.deliver(bad, n=2)
    assert outcome.replayed and outcome.state == "published"
    assert r.ledger.row(env["command_id"])["state"] == "published"


def test_wrong_type_is_rejected(r):
    env = make_command()
    env["type"] = "bloodbank.project.artifact.published"
    outcome, _ = r.deliver(env)
    assert outcome.state == "rejected"


# ---------------------------------------------------------------- digest / policy


def test_digest_mismatch_is_rejected_and_nothing_written(r):
    env = make_command()
    env["data"]["artifact"]["files"][0]["inline"]["data"] = "tampered\n"  # sha/bytes untouched
    contract.validate_command(env)  # the contract cannot see it: the service re-hashes
    outcome, delivery = r.deliver(env)
    assert outcome.state == "rejected" and delivery.acked == 1
    assert last_reply(r)["data"]["error"]["code"] == "digest_mismatch"
    assert r.store.put_count == 0 and not r.store.objects and r.policy.calls == 0
    assert r.ledger.final_reply(env["command_id"]) is not None


def test_a_fast_lane_artifact_over_the_byte_cap_is_rejected_before_any_fetch_or_write(r, monkeypatch):
    """DW-17: the fast lane holds every file in memory, so one service-level cap covers every producer."""
    assert pipeline_mod.FAST_LANE_MAX_BYTES == 1 << 30
    monkeypatch.setattr(pipeline_mod, "FAST_LANE_MAX_BYTES", 100)
    env = make_command(files={"index.html": "<p>ok</p>\n", "big.bin": b"\x00" * 200}, refs={"big.bin"})
    # the ref is not staged: a fetch would answer staged_blob_missing (retryable), so too_large proves no fetch
    outcome, delivery = r.deliver(env)
    assert outcome.state == "rejected" and delivery.acked == 1
    error = last_reply(r)["data"]["error"]
    assert error["code"] == "too_large" and error["retryable"] is False
    assert "video" in error["message"] and "split" in error["message"]
    assert r.store.put_count == 0 and not r.store.objects and r.policy.calls == 0
    assert r.ledger.final_reply(env["command_id"]) is not None


def test_a_fast_lane_artifact_exactly_at_the_byte_cap_is_published(r, monkeypatch):
    env = make_command(files={"index.html": "x" * 100})
    monkeypatch.setattr(pipeline_mod, "FAST_LANE_MAX_BYTES", 100)
    assert r.deliver(env)[0].state == "published"


def test_length_mismatch_is_rejected(r):
    env = make_command()
    env["data"]["artifact"]["files"][0]["bytes"] += 1
    assert r.deliver(env)[0].state == "rejected"
    assert last_reply(r)["data"]["error"]["code"] == "digest_mismatch"


def test_bad_base64_is_rejected(r):
    env = make_command(files={"index.html": "x", "a.bin": b"\xff\xfe\x00"})
    env["data"]["artifact"]["files"][0]["inline"] = {"encoding": "base64", "data": "!!!notbase64"}
    outcome, _ = r.deliver(env)
    assert outcome.state == "rejected" and r.store.put_count == 0


def test_binary_inline_roundtrips(r):
    blob = bytes(range(256))
    env = make_command(files={"index.html": "<p>x</p>", "data.bin": blob})
    assert r.deliver(env)[0].state == "published"
    assert r.store.objects[("minio-projects", "bloodbank/2026-12-04/contract-probe-artifact-create/data.bin")][0] == blob


def test_policy_refusal_is_rejected_with_the_ports_code(r):
    r.policy.refusal = Refusal("key_material", "files[1] holds private-key material")
    env = make_command()
    outcome, delivery = r.deliver(env)
    assert outcome.state == "rejected" and delivery.acked == 1
    error = last_reply(r)["data"]["error"]
    assert error == {
        "code": "key_material", "message": "files[1] holds private-key material", "retryable": False,
    }
    assert r.store.put_count == 0 and not r.bus.fact_publishes
    assert r.ledger.final_reply(env["command_id"]) is not None


def test_refusal_message_with_a_path_falls_back_to_generic(r):
    r.policy.refusal = Refusal("credential_file", "refused /home/someone/.ssh/id_rsa")
    assert r.deliver(make_command())[0].state == "rejected"
    reply = last_reply(r)
    assert reply["data"]["error"]["code"] == "credential_file"
    assert "/home" not in reply["data"]["error"]["message"]
    assert_wire_valid(r.bus)


def test_refusal_raised_by_a_port_is_rejected_too(r):
    class Raising:
        def check(self, view, items, progress=None):
            raise Refusal("internal_link", "links to an internal host")

    r.pipeline.ports.policy = Raising()
    assert r.deliver(make_command())[0].state == "rejected"


# ---------------------------------------------------------------- staging


def test_ref_without_staging_is_failed_and_not_final(rig):
    r = rig(staging=False)
    files = {"index.html": "<p>big</p>\n", "a.css": "x{}\n"}
    env = make_command(files=files, refs={"index.html"})
    outcome, delivery = r.deliver(env)
    assert outcome.state == "failed" and delivery.acked == 1
    error = last_reply(r)["data"]["error"]
    assert (error["code"], error["retryable"]) == ("staging_unavailable", True)
    assert r.store.put_count == 0
    row = r.ledger.row(env["command_id"])
    assert row["state"] == "failed" and row["final"] == 0


def test_failed_then_resend_reruns_to_a_new_terminal_reply(rig):
    r = rig(staging=False)
    files = {"index.html": "<p>big</p>\n", "a.css": "x{}\n"}
    env = make_command(files=files, refs={"index.html"})
    assert r.deliver(env)[0].state == "failed"
    staging = FakeStaging(r.log, r.chaos)
    r.pipeline.ports.staging = staging
    staging.add(files["index.html"].encode())
    outcome, _ = r.deliver(env, n=2)
    assert outcome.state == "published" and not outcome.replayed
    assert [d["data"]["state"] for d in r.bus.reply_docs()] == ["failed", "published"]
    assert r.ledger.row(env["command_id"])["final"] == 1
    assert len(r.store.keys()) == 2


def test_missing_staged_blob_is_failed_retryable(r):
    files = {"index.html": "<p>big</p>\n"}
    env = make_command(files=files, refs={"index.html"})  # blob never staged
    outcome, delivery = r.deliver(env)
    assert outcome.state == "failed" and delivery.acked == 1
    assert last_reply(r)["data"]["error"]["code"] == "staged_blob_missing"
    assert r.ledger.row(env["command_id"])["final"] == 0


def test_mixed_inline_and_ref_files_land_in_one_artifact_and_one_fact(r):
    files = {"index.html": "<p>inline</p>\n", "blob.bin": b"\x00\x01big\xff" * 50}
    env = make_command(files=files, refs={"blob.bin"})
    r.stage(files, {"blob.bin"})
    outcome, _ = r.deliver(env)
    assert outcome.state == "published"
    keys = r.store.keys()
    assert keys == manifest_keys(env) and len(keys) == 2
    prefix = view_of(env).prefix
    assert r.store.objects[("minio-projects", prefix + "blob.bin")][0] == files["blob.bin"]
    assert len(r.bus.fact_docs()) == 1


def test_a_blob_that_vanishes_between_reads_publishes_nothing_and_a_restage_resend_publishes(r):
    files = {"a.css": "x{}\n", "b.bin": b"B" * 64, "index.html": "<p>i</p>\n"}
    env = make_command(files=files, refs={"a.css", "b.bin"})
    r.stage(files, {"a.css", "b.bin"})
    staging = r.staging
    gone = hashlib.sha256(files["b.bin"]).hexdigest()
    real_fetch = staging.fetch

    def fetch(sha256):
        data = real_fetch(sha256)
        staging.blobs.pop(gone, None)  # blob 2 expires right after blob 1 was read
        return data

    staging.fetch = fetch
    outcome, delivery = r.deliver(env)
    assert outcome.state == "failed" and delivery.acked == 1
    error = last_reply(r)["data"]["error"]
    assert (error["code"], error["retryable"]) == ("staged_blob_missing", True)
    assert r.store.put_count == 0
    assert r.ledger.row(env["command_id"])["final"] == 0
    staging.fetch = real_fetch
    r.stage(files, {"a.css", "b.bin"})
    assert r.deliver(env, n=2)[0].state == "published"
    assert len(r.store.keys()) == 3 and r.ledger.row(env["command_id"])["final"] == 1


def test_staged_blob_with_wrong_bytes_is_rejected(r):
    files = {"index.html": "<p>big</p>\n"}
    env = make_command(files=files, refs={"index.html"})
    r.staging.blobs[hashlib.sha256(files["index.html"].encode()).hexdigest()] = b"swapped"
    assert r.deliver(env)[0].state == "rejected"
    assert last_reply(r)["data"]["error"]["code"] == "digest_mismatch"


# ---------------------------------------------------------------- transient / exhausted


def test_nak_delay_curve():
    assert [nak_delay(n) for n in (1, 2, 3, 4, 9, 10, 19, 20)] == [1, 2, 4, 8, 256, 300, 300, 300]


@pytest.mark.parametrize("port", ["store", "verifier", "reply"])
def test_transient_error_naks_with_backoff(r, port):
    env = make_command()
    if port == "store":
        r.store.fail_put = RuntimeError("minio down")
    elif port == "verifier":
        r.verifier.corrupt = True
    else:
        r.bus.fail_reply = ConnectionError("bus down")
    outcome, delivery = r.deliver(env, n=3)
    assert outcome.disposition == "nak" and delivery.naks == [4.0] and delivery.acked == 0
    assert not r.bus.replies
    if port == "reply":
        # committed before the reply failed: the redelivery answers from the ledger
        r.bus.fail_reply = None
        again, _ = r.deliver(env, n=4)
        assert again.replayed and again.state == "published"
    else:
        assert r.ledger.final_reply(env["command_id"]) is None


def test_transient_then_success_on_retry(r):
    env = make_command()
    r.store.fail_put = TransientError("blip")
    assert r.deliver(env, n=1)[0].disposition == "nak"
    r.store.fail_put = None
    outcome, delivery = r.deliver(env, n=2)
    assert outcome.state == "published" and delivery.acked == 1


def test_hub_failure_is_best_effort(r):
    r.hubs.raises = RuntimeError("hub token expired")
    outcome, _ = r.deliver(make_command())
    assert outcome.state == "published"
    assert "indexes" not in last_reply(r)["data"]


def test_exhausted_retries_reply_failed_and_dead_letter(r):
    env = make_command()
    r.store.fail_put = RuntimeError("minio down")
    outcome, delivery = r.deliver(env, n=MAX_DELIVER)
    assert outcome.state == "failed" and outcome.code == "retries_exhausted"
    assert (outcome.kind, outcome.host) == ("page", "minio-projects")  # metrics must not relabel it unknown
    assert delivery.acked == 1 and not delivery.naks
    error = last_reply(r)["data"]["error"]
    assert error["code"] == "retries_exhausted" and error["retryable"] is True
    assert "RuntimeError" in error["message"]
    (dead,) = r.ledger.dead_letters()
    assert dead["command_id"] == env["command_id"]
    assert dead["idempotency_key"] == env["idempotency_key"]
    assert dead["artifact_id"] == view_of(env).artifact_id
    assert dead["error"] == "RuntimeError: minio down" and dead["deliveries"] == MAX_DELIVER
    assert r.ledger.row(env["command_id"])["final"] == 0
    assert r.ledger.final_reply(env["command_id"]) is None  # failed is not sticky
    assert_wire_valid(r.bus)


def test_dead_letter_error_is_scrubbed_and_truncated(r):
    token = "fedcba9876543210fedcba9876543210"
    env = make_command(share=True, token=token)
    r.store.fail_put = RuntimeError(f"PUT /share/{token}/x failed " + "z" * 900)
    r.deliver(env, n=MAX_DELIVER)
    (dead,) = r.ledger.dead_letters()
    assert token not in dead["error"] and "<share-token>" in dead["error"]
    assert len(dead["error"]) <= 500
    assert token not in json.dumps(r.bus.reply_docs())


def test_exhausted_after_final_row_just_acks(r):
    env = make_command()
    r.deliver(env)
    r.bus.fail_reply = ConnectionError("bus down")
    outcome, delivery = r.deliver(env, n=MAX_DELIVER)
    assert delivery.acked == 1 and not r.ledger.dead_letters()


# ---------------------------------------------------------------- share, prune, cap


def test_share_publish_never_carries_the_token(r):
    token = "0123456789abcdef0123456789abcdef"
    env = make_command(share=True, token=token, name="shared-thing")
    outcome, _ = r.deliver(env)
    assert outcome.state == "published"
    assert r.store.keys("minio-share") == [f"{token}/shared-thing/assets/style.css", f"{token}/shared-thing/index.html"]
    assert not r.store.keys("minio-projects")
    sha = hashlib.sha256(token.encode()).hexdigest()
    reply = last_reply(r)
    assert "entry_url" not in reply["data"]["artifact"] and reply["data"]["artifact"]["share_token_sha256"] == sha
    assert "indexes" not in reply["data"] and r.hubs.calls == 0
    fact = r.bus.fact_docs()[0]
    assert fact["data"]["artifact"]["share_token_sha256"] == sha and "entry_url" not in fact["data"]["artifact"]
    wire = json.dumps(r.bus.reply_docs()) + json.dumps(r.bus.fact_docs())
    assert token not in wire
    assert r.ledger.head(view_of(env).location)["share_token_sha256"] == sha
    # same bytes under a new token are a different location: applied, not duplicate
    other = make_command(share=True, token="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", name="shared-thing")
    assert r.deliver(other)[0].state == "published"
    assert_wire_valid(r.bus)


# ---------------------------------------------------------------- private (story 5.1)


def test_private_publish_stores_under_slug_and_name_and_carries_no_url(r):
    env = make_command(private=True, name="captured-doc")
    outcome, _ = r.deliver(env)
    assert outcome.state == "published"
    assert r.store.keys("minio-private") == [
        "bloodbank/captured-doc/assets/style.css",
        "bloodbank/captured-doc/index.html",
    ]
    assert not r.store.keys("minio-projects") and not r.store.keys("minio-share")
    view = view_of(env)
    assert (view.host, view.prefix, view.url_date) == ("minio-private", "bloodbank/captured-doc/", None)
    assert view.location == "minio-private|bloodbank||captured-doc"
    reply = last_reply(r)
    artifact = reply["data"]["artifact"]
    assert artifact["host"] == "minio-private"
    for key in ("entry_url", "url_date", "share_token_sha256"):
        assert key not in artifact
    assert "indexes" not in reply["data"] and r.hubs.calls == 0
    fact_art = r.bus.fact_docs()[0]["data"]["artifact"]
    assert fact_art["host"] == "minio-private"
    for key in ("entry_url", "url_date", "share_token_sha256"):
        assert key not in fact_art
    assert reply["data"]["event_ids"] == [env["idempotency_key"]]
    assert_wire_valid(r.bus)


def test_private_is_verified_by_the_verifier_for_that_host_and_writes_no_hub(r):
    env = make_command(private=True, name="captured-doc", index=True)
    r.deliver(env)
    assert r.hubs.calls == 0
    assert not [k for k in r.store.keys("minio-private") if "index-" in k]


def test_private_republish_same_bytes_is_duplicate_and_other_bytes_supersede_one_location(r):
    first = make_command(private=True, name="captured-doc", files=A)
    assert r.deliver(first)[0].state == "published"
    puts = r.store.put_count
    # the same bytes a day later are still the same location: duplicate, not a per-day copy
    again = make_command(private=True, name="captured-doc", files=A, requested_at=NEWER)
    assert r.deliver(again)[0].state == "duplicate" and r.store.put_count == puts
    assert last_reply(r)["data"]["event_ids"] == [first["idempotency_key"]]
    second = make_command(private=True, name="captured-doc", files=B, requested_at=NEWER)
    assert r.deliver(second)[0].state == "published"
    assert r.store.keys("minio-private") == ["bloodbank/captured-doc/index.html"]
    assert r.store.objects[("minio-private", "bloodbank/captured-doc/index.html")][0] == b"<p>B</p>\n"
    assert_wire_valid(r.bus)


def test_private_prune_removes_stale_objects_only_under_slug_and_name(r):
    r.store.seed("minio-private", "bloodbank/captured-doc/stale.txt")
    r.store.seed("minio-private", "bloodbank/captured-doc-2/keep.txt")
    r.store.seed("minio-private", "other/captured-doc/keep.txt")
    env = make_command(private=True, name="captured-doc", files={"index.html": "<p>v2</p>\n"})
    assert r.deliver(env)[0].state == "published"
    assert r.store.keys("minio-private") == sorted(
        manifest_keys(env) + ["bloodbank/captured-doc-2/keep.txt", "other/captured-doc/keep.txt"]
    )


def test_a_head_with_the_object_gone_is_republished_for_private_too(r):
    env = make_command(private=True, name="captured-doc")
    r.deliver(env)
    for key in r.store.keys("minio-private"):
        r.store.delete("minio-private", key)
    assert r.deliver(make_command(private=True, name="captured-doc"))[0].state == "published"
    assert r.store.keys("minio-private") == manifest_keys(env)


def test_prune_removes_stale_objects_only_under_the_prefix(r):
    prefix = "bloodbank/2026-12-04/contract-probe-artifact-create/"
    r.store.seed("minio-projects", prefix + "stale.txt")
    r.store.seed("minio-projects", prefix + "sub/stale2.txt")
    r.store.seed("minio-projects", "bloodbank/2026-12-04/contract-probe-artifact-create-2/keep.txt")
    r.store.seed("minio-projects", "bloodbank/2026-12-03/contract-probe-artifact-create/keep.txt")
    env = make_command()
    assert r.deliver(env)[0].state == "published"
    assert r.store.keys() == sorted(
        manifest_keys(env)
        + [
            "bloodbank/2026-12-04/contract-probe-artifact-create-2/keep.txt",
            "bloodbank/2026-12-03/contract-probe-artifact-create/keep.txt",
        ]
    )


def test_share_prune_removes_stale_objects_only_under_the_token_and_name(r):
    token, other = "0123456789abcdef" * 2, "fedcba9876543210" * 2
    r.store.seed("minio-share", f"{token}/shared/stale.txt")
    r.store.seed("minio-share", f"{token}/shared-2/keep.txt")
    r.store.seed("minio-share", f"{other}/shared/keep.txt")
    env = make_command(files={"index.html": "<p>v2</p>\n"}, share=True, token=token, name="shared")
    assert r.deliver(env)[0].state == "published"
    assert r.store.keys("minio-share") == sorted(
        manifest_keys(env) + [f"{token}/shared-2/keep.txt", f"{other}/shared/keep.txt"]
    )
    assert f"{token}/shared/stale.txt" not in r.store.keys("minio-share")


def test_fact_is_capped_at_255_files_entry_first(r):
    files = {f"f{i:03d}.txt": f"file {i}\n" for i in range(300)}
    files["zz-entry.html"] = "<p>entry</p>\n"
    env = make_command(files=files, entry="zz-entry.html")
    outcome, _ = r.deliver(env)
    assert outcome.state == "published"
    fact = r.bus.fact_docs()[0]
    paths = [f["path"] for f in fact["data"]["artifact"]["files"]]
    assert len(paths) == 255 and "zz-entry.html" in paths and paths == sorted(paths)
    assert fact["data"]["artifact"]["file_count"] == 255
    assert fact["id"] != env["idempotency_key"]
    assert last_reply(r)["data"]["event_ids"] == [fact["id"]]
    assert last_reply(r)["data"]["artifact"]["file_count"] == 301
    assert len(r.store.keys()) == 301
    assert_wire_valid(r.bus)
    # a duplicate of the capped artifact names the same fact id
    out2, _ = r.deliver(make_command(files=files, entry="zz-entry.html"))
    assert out2.state == "duplicate" and last_reply(r)["data"]["event_ids"] == [fact["id"]]


# ---------------------------------------------------------------- AD-10 order, progress


def collapse(log):
    out = []
    for item in log:
        if not out or out[-1] != item:
            out.append(item)
    return out


def test_ad10_step_order(rig, monkeypatch):
    r = rig(recording=True)
    real = contract.validate_command

    def recording(envelope, *a, **kw):
        r.log.append("validate")
        return real(envelope, *a, **kw)

    monkeypatch.setattr(contract, "validate_command", recording)
    files = {"index.html": "<p>claim check</p>\n", "a.css": "x{}\n"}
    env = make_command(files=files, refs={"index.html"})
    r.stage(files, {"index.html"})
    outcome, _ = r.deliver(env)
    assert outcome.state == "published"
    assert collapse(r.log) == [
        "validate", "ledger", "head", "stage", "policy", "put", "verify", "list",
        "hubs", "commit", "reply", "ack", "fact",
    ]


def test_ad10_order_with_a_prune_delete(rig, monkeypatch):
    r = rig(recording=True)
    r.store.seed("minio-projects", "bloodbank/2026-12-04/contract-probe-artifact-create/old.txt")
    r.deliver(make_command())
    assert collapse(r.log)[collapse(r.log).index("verify"):][:4] == ["verify", "list", "delete", "hubs"]


def test_progress_acks_at_each_step_and_per_object(r):
    def calls(count):
        files = {f"f{i}.txt": f"file {i}\n" for i in range(count)}
        files["index.html"] = "<p>x</p>\n"
        name = f"progress-{count}"
        outcome, delivery = r.deliver(make_command(files=files, name=name))
        assert outcome.state == "published"
        return delivery.progress_calls

    one, five = calls(1), calls(5)  # 2 files vs 6 files: 4 more objects
    # materialize, write and verify each ack once per object
    assert five - one >= 3 * 4


def test_the_policy_gets_a_progress_tick_that_acks_the_delivery(r):
    """A long share lint ticks between chunks (``re`` holds the GIL, so a heartbeat thread cannot)."""

    class Ticking:
        def __init__(self, ticks):
            self.ticks = ticks

        def check(self, view, items, progress=None):
            for _ in range(self.ticks):
                progress()
            return None

    counts = {}
    for ticks in (0, 3):
        r.pipeline.ports.policy = Ticking(ticks)
        outcome, delivery = r.deliver(make_command(name=f"tick-{ticks}"))
        assert outcome.state == "published"
        counts[ticks] = delivery.progress_calls
    assert counts[3] - counts[0] == 3


def test_every_reply_and_fact_validates_across_states(r):
    r.deliver(make_command(files=A, requested_at=NEWER))
    r.deliver(make_command(files=A))
    r.deliver(make_command(files=B, requested_at=LATE), headers={"Bb-Resend": "1"})
    r.policy.refusal = Refusal("key_material", "no")
    r.deliver(make_command(files=B, name="other"))
    states = [d["data"]["state"] for d in r.bus.reply_docs()]
    assert states == ["published", "duplicate", "superseded", "rejected"]
    assert_wire_valid(r.bus)


def test_stdlib_only_sources():
    root = Path(__file__).resolve().parents[1]
    pattern = re.compile(r"^\s*(import|from)\s+(nats|boto3)\b", re.MULTILINE)
    for path in list(root.rglob("*.py")):
        if "artifact_service/adapters/" in path.as_posix():
            continue  # the only place nats-py and boto3 may be imported
        assert not pattern.search(path.read_text()), path


# ---------------------------------------------------------------- hygiene and poison input

MARKER = "INLINE-ECHO-MARKER-91c4"


def test_schema_failure_never_echoes_inline_bytes(r, monkeypatch):
    """jsonschema's message can quote the offending instance, inline data included."""

    def schema_fail(envelope, *a, **kw):
        raise contract.EnvelopeInvalid(
            "envelope failed JSON Schema validation against artifact.create.json at "
            "data/artifact/files/0/inline: "
            f"{{'encoding': 'utf8', 'data': '{MARKER}'}} is not valid under any of the given schemas"
        )

    monkeypatch.setattr(contract, "validate_command", schema_fail)
    env = make_command(files={"index.html": f"<p>{MARKER}</p>\n"})
    outcome, delivery = r.deliver(env)
    assert outcome.state == "rejected" and delivery.acked == 1
    reply = last_reply(r)
    assert reply["data"]["error"]["code"] == "contract_violation"
    assert "validation against artifact.create.json at data/artifact/files/0/inline" in (
        reply["data"]["error"]["message"]
    )
    assert MARKER not in json.dumps(reply) and MARKER not in r.bus.replies[0][0].decode()
    assert MARKER not in r.table_text()


def test_share_token_is_scrubbed_from_a_rejected_reply(r):
    token = "fedcba9876543210fedcba9876543210"
    r.policy.refusal = Refusal("internal_link", f"link carries {token} in its query")
    env = make_command(share=True, token=token)
    outcome, _ = r.deliver(env)
    assert outcome.state == "rejected"
    reply = last_reply(r)
    assert token not in r.bus.replies[0][0].decode()
    assert "<share-token>" in reply["data"]["error"]["message"]
    assert token not in r.table_text()


def test_overflowing_timestamp_is_rejected_not_retried(r):
    env = make_command(requested_at="0001-01-01T00:00:00+05:00")
    outcome, delivery = r.deliver(env)
    assert outcome.state == "rejected" and delivery.acked == 1 and not delivery.naks
    assert last_reply(r)["data"]["error"]["code"] == "contract_violation"
    assert r.ledger.final_reply(env["command_id"]) is not None


def test_deeply_nested_json_is_acked_without_reply(r):
    outcome, delivery = r.deliver(b"[" * 200000 + b"]" * 200000)
    assert delivery.acked == 1 and not r.bus.replies and outcome.code == "unrecoverable"


def test_validator_unavailable_naks_instead_of_rejecting(r, monkeypatch):
    def unavailable(envelope, *a, **kw):
        raise contract.ValidationUnavailable("jsonschema is not installed")

    monkeypatch.setattr(contract, "validate_command", unavailable)
    env = make_command()
    outcome, delivery = r.deliver(env, n=2)
    assert outcome.disposition == "nak" and delivery.naks == [2.0] and delivery.acked == 0
    assert not r.bus.replies and r.ledger.row(env["command_id"]) is None


# ---------------------------------------------------------------- follow-up review gaps


def test_index_false_skips_the_hub_rewrite(r):
    outcome, _ = r.deliver(make_command(index=False))
    assert outcome.state == "published"
    assert r.hubs.calls == 0 and "indexes" not in last_reply(r)["data"]


@pytest.mark.parametrize(
    "media_type, expected",
    [
        ("text/html", "text/html; charset=utf-8"),
        ("TEXT/Plain; charset=latin-1", "text/plain; charset=utf-8"),
        ("application/json", "application/json; charset=utf-8"),
        ("application/ld+json", "application/ld+json; charset=utf-8"),
        ("application/atom+xml", "application/atom+xml; charset=utf-8"),
        ("image/svg+xml", "image/svg+xml; charset=utf-8"),
        ("application/octet-stream", "application/octet-stream"),
        ("image/png", "image/png"),
    ],
)
def test_content_type_for(media_type, expected):
    assert contract.content_type_for(media_type) == expected


def test_binary_object_is_stored_without_a_charset(r):
    env = make_command(files={"index.html": "<p>x</p>", "data.bin": bytes(range(256))})
    assert r.deliver(env)[0].state == "published"
    key = "bloodbank/2026-12-04/contract-probe-artifact-create/data.bin"
    assert r.store.objects[("minio-projects", key)][1] == "application/octet-stream"


@pytest.mark.parametrize("fallback", ["id", "ordering_key", "derived_key"])
def test_an_invalid_command_is_answered_through_each_id_fallback(r, fallback):
    env = make_command()
    env["data"]["artifact"]["manifest_sha256"] = "0" * 64  # invalid either way
    if fallback == "id":
        del env["command_id"]  # command_id comes from the CloudEvents id
    elif fallback == "ordering_key":
        env["data"]["project"]["slug"] = "NOT A SLUG"  # slug comes from ordering_key
    else:
        del env["idempotency_key"]  # the key is re-derived from data
    expected_key = env.get("idempotency_key") or project_artifact_create_idempotency_key(env["data"])
    outcome, delivery = r.deliver(env)
    assert outcome.state == "rejected" and delivery.acked == 1
    reply = last_reply(r)
    assert reply["data"]["command_id"] == env["id"]
    assert reply["data"]["idempotency_key"] == expected_key
    assert reply["ordering_key"] == "project:bloodbank"
    assert reply["data"]["error"]["code"] == "contract_violation"
    assert r.ledger.final_reply(env["id"]) is not None
    assert_wire_valid(r.bus)


def test_prune_ignores_keys_an_over_listing_store_returns(r):
    real_list = r.store.list_keys
    r.store.list_keys = lambda host, prefix: real_list(host, "")  # an S3 listing that over-returns
    sibling = "bloodbank/2026-12-04/contract-probe-artifact-create-2/keep.txt"
    other_day = "bloodbank/2026-12-03/contract-probe-artifact-create/keep.txt"
    r.store.seed("minio-projects", sibling)
    r.store.seed("minio-projects", other_day)
    env = make_command()
    assert r.deliver(env)[0].state == "published"
    assert r.store.keys() == sorted(manifest_keys(env) + [sibling, other_day])


def test_exhausted_with_the_bus_down_naks_and_keeps_the_dead_letter(r):
    env = make_command()
    r.store.fail_put = RuntimeError("minio down")
    r.bus.fail_reply = ConnectionError("bus down")
    outcome, delivery = r.deliver(env, n=MAX_DELIVER)
    assert outcome.disposition == "nak" and outcome.code == "retries_exhausted"
    assert delivery.naks == [nak_delay(MAX_DELIVER)] and delivery.acked == 0
    (dead,) = r.ledger.dead_letters()
    assert dead["command_id"] == env["command_id"]
    assert r.ledger.row(env["command_id"])["final"] == 0


def test_a_lone_surrogate_share_token_never_escapes_handle(r):
    env = make_command(share=True)
    raw = json.dumps(env).replace("0123456789abcdef0123456789abcdef", "\\ud800abc")
    outcome, delivery = r.deliver(raw.encode())  # idempotency_key present: answerable
    assert outcome.state == "rejected" and delivery.acked == 1
    keyless = json.loads(raw)
    del keyless["idempotency_key"]  # the key must be re-derived, and that cannot encode it
    outcome, delivery = r.deliver(json.dumps(keyless).encode())
    assert delivery.acked == 1 and outcome.code == "unrecoverable"


# ---------------------------------------------------------------- video/gallery that nothing serves


@pytest.mark.parametrize("fixture_name,kind", [("command.video", "video"), ("command.gallery", "gallery")])
def test_a_valid_video_command_is_rejected_kind_not_served_and_stores_nothing(r, fixture_name, kind):
    """Story 3.1 makes video/gallery valid; stories 3.2 and 3.4 serve them only where a video sink AND an
    encoder are wired (tests/test_video.py, tests/test_gallery.py). This rig has neither port,
    like a unit with video unwired: the service answers once, permanently, with no ``accepted``,
    and never lets the command reach the page/file/folder write path."""
    env = json.loads((FIXTURES / f"project.artifact.create.{fixture_name}.json").read_text())
    view = contract.validate_command(env)
    assert (view.host, view.kind) == ("r2-video", kind)
    # story 3.3: one name is one URL, so the ordering location is the name alone (no slug)
    assert view.location == f"r2-video|{env['data']['artifact']['name']}"
    assert view.prefix == env["data"]["artifact"]["video"]["token"] + "/"

    outcome, delivery = r.deliver(env)
    assert (outcome.disposition, outcome.state, outcome.code) == ("acked", "rejected", "kind_not_served")
    assert delivery.acked == 1 and not delivery.naks
    reply = last_reply(r)
    assert reply["data"]["state"] == "rejected"
    assert reply["data"]["error"]["code"] == "kind_not_served"
    assert reply["data"]["error"]["retryable"] is False
    assert [d["data"]["state"] for d in r.bus.reply_docs()] == ["rejected"]  # no accepted
    assert reply["data"]["idempotency_key"] == env["idempotency_key"]
    assert reply["causationid"] == env["command_id"]
    # nothing stored, no fact, no outbox, no staging read
    assert not r.store.objects and r.store.put_count == 0
    assert not r.bus.facts_by_id and r.ledger.pending_outbox() == []
    assert r.hubs.calls == 0
    assert r.ledger.final_reply(env["command_id"]) is not None
    assert_wire_valid(r.bus)
    # a redelivery replays the same rejection, byte for byte, with no retry
    r.deliver(env, n=2)
    assert r.bus.replies[1][0] == r.bus.replies[0][0]
    assert r.store.put_count == 0



def test_a_missing_fact_schema_is_transient_not_a_contract_violation(r, monkeypatch):
    # The checker's own fault (the published fact's registered schema cannot be loaded) must nak and retry, never answer a valid
    # command contract_violation, retryable false (MOBI-60 return review: SchemaUnavailable).
    import core.validate as validate

    real = validate._load_schema

    def load(path):
        if path.endswith("artifact.published.json"):
            raise FileNotFoundError(path)
        return real(path)

    monkeypatch.setattr(validate, "_load_schema", load)
    outcome, delivery = r.deliver(make_command())
    assert outcome.disposition == "nak" and delivery.acked == 0, outcome
    assert not r.store.objects
    monkeypatch.setattr(validate, "_load_schema", real)
    assert r.deliver(make_command(), n=2)[0].state != "rejected"
